// Orca CLI로 Antigravity 계정 목록과 선택/활성 상태를 읽고 동기화를 요청하는 경계

import Foundation

/// Orca selection and reported chat state are independent of the agy login.
struct OrcaAccounts {
    struct Account: Decodable, Equatable {
        let id: String
        let email: String?

        func matches(email: String) -> Bool {
            guard let own = self.email, !email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return false }
            return own.trimmingCharacters(in: .whitespacesAndNewlines)
                .caseInsensitiveCompare(
                    email.trimmingCharacters(in: .whitespacesAndNewlines)
                ) == .orderedSame
        }
    }

    /// `result.antigravity` from `orca account list --json`.
    ///
    struct Snapshot: Decodable, Equatable {
        let selectedAccountId: String?
        let activeAccountId: String?
        let chatUsesAgy: Bool?
        let chatAgySignedOut: Bool?
        let accounts: [Account]

        enum ChatAuth: Equatable {
            case usesAgy
            case agySignedOut
            case unconfirmed
            case unknown
        }

        /// What Orca reports about chat's Antigravity sign-in. A missing field
        /// is "unknown" (older Orca); an explicit false is unconfirmed.
        var chatAuth: ChatAuth {
            if chatAgySignedOut == true { return .agySignedOut }
            if selectionDiffersFromActive(id: selectedAccountId) { return .unconfirmed }
            if chatUsesAgy == true { return .usesAgy }
            if chatUsesAgy != nil || chatAgySignedOut != nil { return .unconfirmed }
            return .unknown
        }

        func isSelected(id: String?) -> Bool {
            guard let id, let selectedAccountId else { return false }
            return id == selectedAccountId
        }

        /// Nil when Orca did not report the active account.
        func isActive(id: String?) -> Bool? {
            guard let activeAccountId else { return nil }
            return id != nil && id == activeAccountId
        }

        /// Compare two Orca fields only. Neither proves the CLI login.
        func selectionDiffersFromActive(id: String?) -> Bool {
            guard let id, let selectedAccountId, let activeAccountId else { return false }
            return id == selectedAccountId && selectedAccountId != activeAccountId
        }
    }

    enum Failure: LocalizedError, Equatable {
        case commandFailed
        case invalidResponse
        case accountNotFound
        case ambiguousAccount
        case confirmationMismatch
        case syncFailed

        var errorDescription: String? {
            switch self {
            case .commandFailed:
                return "Orca did not respond. Try again."
            case .invalidResponse:
                return "Orca returned an unexpected account list."
            case .accountNotFound:
                return "That Antigravity account is not available in Orca."
            case .ambiguousAccount:
                return "More than one Orca account uses this email. Switch it in Orca instead."
            case .confirmationMismatch:
                return "Orca did not confirm the account switch. Try again."
            case .syncFailed:
                return "The Antigravity account sync did not finish. Try again."
            }
        }
    }

    typealias Runner = (_ executable: String, _ arguments: [String], _ timeout: TimeInterval)
        throws -> CswapCLI.Output
    typealias Sync = (_ accountID: String, _ email: String) throws -> Void

    static let defaultExecutablePath = "/Applications/Orca.app/Contents/Resources/bin/orca"

    let executablePath: String
    private let runner: Runner
    private let sync: Sync

    init(
        executablePath: String = OrcaAccounts.defaultExecutablePath,
        runner: @escaping Runner = { executable, arguments, timeout in
            try CswapCLI.run(executable: executable, arguments: arguments, timeout: timeout)
        },
        sync: @escaping Sync = { accountID, email in
            try CswapCLI.syncAntigravityAccount(accountID: accountID, email: email)
        }
    ) {
        self.executablePath = executablePath
        self.runner = runner
        self.sync = sync
    }

    var isInstalled: Bool {
        FileManager.default.isExecutableFile(atPath: executablePath)
    }

    /// `orca account list --json`, decoding only the Antigravity section.
    func list() throws -> Snapshot {
        let output: CswapCLI.Output
        do {
            output = try runner(executablePath, ["account", "list", "--json"], Timeout.list)
        } catch {
            throw Failure.commandFailed
        }
        guard output.status == 0 else { throw Failure.commandFailed }
        do {
            return try JSONDecoder().decode(Envelope.self, from: output.stdout).snapshot()
        } catch {
            throw Failure.invalidResponse
        }
    }

    /// Asks `cswap antigravity sync` to select `email` for Orca and switch the
    /// shared agy login in one locked, verified command.
    ///
    /// The just-read list must contain exactly one account with this email and
    /// that account must be the expected ID. Sync runs even when Orca already
    /// selects it: the agy login or chat authentication can still be out of
    /// sync. A fresh list must then confirm the selected ID and unique email.
    @discardableResult
    func select(expectedID: String, email: String) throws -> Snapshot {
        let before = try list()
        let matches = before.accounts.filter { $0.matches(email: email) }
        guard !matches.isEmpty else { throw Failure.accountNotFound }
        guard matches.count == 1, let target = matches.first else {
            throw Failure.ambiguousAccount
        }

        guard target.id == expectedID, !target.id.isEmpty else { throw Failure.accountNotFound }

        do {
            try sync(target.id, email)
        } catch let failure as CswapCLI.Failure {
            // These messages are fixed text or already redacted by CswapCLI.
            throw failure
        } catch {
            throw Failure.syncFailed
        }

        let after = try list()
        guard after.selectedAccountId == target.id,
              after.accounts.filter({ $0.matches(email: email) }).map(\.id) == [target.id] else {
            throw Failure.confirmationMismatch
        }
        return after
    }

    // MARK: - Decoding

    private struct Envelope: Decodable {
        let ok: Bool
        let result: ResultBody?

        func snapshot() throws -> Snapshot {
            guard ok, let antigravity = result?.antigravity else {
                throw Failure.invalidResponse
            }
            let ids = antigravity.accounts.map(\.id)
            guard Set(ids).count == ids.count, !ids.contains("") else {
                throw Failure.invalidResponse
            }
            return antigravity
        }
    }

    private struct ResultBody: Decodable {
        let antigravity: Snapshot?
    }

    private enum Timeout {
        static let list: TimeInterval = 15
    }
}
