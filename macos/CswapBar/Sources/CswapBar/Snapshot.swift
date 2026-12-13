// 통합 snapshot 봉투를 제공자별로 독립 디코딩하는 모델과 오류 문구

import Foundation

/// One provider's successfully decoded payload, from the integrated snapshot
/// or from a fallback individual command.
enum ProviderPayload {
    case claude(AccountList)
    case chatgpt(ChatGPTUsage)
    case antigravity(AntigravityAccountList)

    /// Newer Claude payloads carry the scheduler hint beside `data`; the
    /// fallback `list --json` carries it inside the object.
    var schedule: ClaudeSchedule? {
        if case .claude(let list) = self { return list.schedule }
        return nil
    }
}

/// A provider failure from the version-1 envelope. The message is fixed,
/// non-secret text from cswap; it is still redacted before display.
struct SnapshotProviderFailure: LocalizedError, Equatable {
    let code: String
    let message: String

    init(code: String, message: String) {
        self.code = code
        self.message = SecretText.redacted(message)
    }

    var errorDescription: String? { message }
}

enum SecretText {
    /// Replaces anything shaped like an email address. Raw stderr and provider
    /// text can reach screenshots; the app never needs to echo an address.
    static func redacted(_ text: String) -> String {
        text.replacingOccurrences(
            of: #"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"#,
            with: "<email>",
            options: .regularExpression
        )
    }
}

/// Decodes `{"version":1,"results":{...}}` one provider at a time, so a broken
/// or failed item never invalidates the providers that did succeed.
enum SnapshotDecoder {
    static let version = 1

    static func decode(
        _ data: Data,
        requested: [Provider]
    ) -> [Provider: Result<ProviderPayload, Error>] {
        let root: [String: Any]
        do {
            guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return failures(requested, message: "cswap returned an unexpected snapshot.")
            }
            root = object
        } catch {
            // Never surface the parser's text: it can quote bytes of the input.
            return failures(requested, message: "cswap returned an unreadable snapshot.")
        }

        guard let version = root["version"] as? Int, version == Self.version else {
            return failures(requested, message: "cswap returned an unsupported snapshot version.")
        }
        guard let results = root["results"] as? [String: Any] else {
            return failures(requested, message: "cswap returned no snapshot results.")
        }

        var decoded: [Provider: Result<ProviderPayload, Error>] = [:]
        for provider in requested {
            decoded[provider] = decode(provider, from: results[provider.rawValue])
        }
        return decoded
    }

    private static func decode(
        _ provider: Provider,
        from raw: Any?
    ) -> Result<ProviderPayload, Error> {
        guard let entry = raw as? [String: Any] else {
            return .failure(SnapshotProviderFailure(
                code: "missing",
                message: "cswap returned no result for \(provider.rawValue)."
            ))
        }

        if (entry["ok"] as? Bool) == false {
            let error = entry["error"] as? [String: Any]
            return .failure(SnapshotProviderFailure(
                code: error?["code"] as? String ?? "unavailable",
                message: (error?["code"] as? String) == "timeout" ? "Timed out" : "Usage unavailable"
            ))
        }

        guard (entry["ok"] as? Bool) == true, let data = entry["data"] else {
            return .failure(SnapshotProviderFailure(
                code: "unavailable",
                message: "Usage unavailable"
            ))
        }

        do {
            return .success(try payload(provider, from: data, schedule: entry["schedule"]))
        } catch {
            // Keep a bad item isolated and never quote its raw contents.
            return .failure(SnapshotProviderFailure(
                code: "decode",
                message: "cswap returned an invalid \(provider.rawValue) result."
            ))
        }
    }

    private static func payload(
        _ provider: Provider,
        from data: Any,
        schedule: Any?
    ) throws -> ProviderPayload {
        let bytes = try JSONSerialization.data(withJSONObject: data, options: .fragmentsAllowed)
        let decoder = JSONDecoder()
        switch provider {
        case .claude:
            let list = try decoder.decode(AccountList.self, from: bytes)
            let sideSchedule = schedule
                .flatMap { try? JSONSerialization.data(withJSONObject: $0, options: .fragmentsAllowed) }
                .flatMap { try? decoder.decode(ClaudeSchedule.self, from: $0) }
            return .claude(AccountList(
                activeAccountNumber: list.activeAccountNumber,
                accounts: list.accounts,
                schedule: sideSchedule ?? list.schedule
            ))
        case .chatgpt:
            return .chatgpt(try decoder.decode(ChatGPTUsage.self, from: bytes))
        case .antigravity:
            return .antigravity(try decoder.decode(AntigravityAccountList.self, from: bytes))
        }
    }

    private static func failures(
        _ providers: [Provider],
        message: String
    ) -> [Provider: Result<ProviderPayload, Error>] {
        let error = SnapshotProviderFailure(code: "protocol", message: message)
        return Dictionary(uniqueKeysWithValues: providers.map { ($0, .failure(error)) })
    }
}
