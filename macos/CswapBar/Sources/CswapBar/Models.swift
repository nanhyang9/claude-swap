import Foundation

// Decodable mirrors of `cswap list --json` (schema v1), `cswap chatgpt --json`,
// `cswap gemini --json` and `cswap antigravity list --json`.
// Every field the app does not strictly need is optional, so additive schema
// changes on the Python side never break decoding.

struct UsageWindow: Decodable, Hashable {
    let pct: Double
    let resetsAt: String?
    let name: String?  // per-model ("scoped") windows only

    var resetDate: Date? { resetsAt.flatMap(ISODate.parse) }
}

struct AccountUsage: Decodable, Hashable {
    let fiveHour: UsageWindow?
    let sevenDay: UsageWindow?
    let scoped: [UsageWindow]?
}

struct Account: Decodable, Identifiable, Hashable {
    let number: Int
    let email: String
    let alias: String?
    let active: Bool
    let disabled: Bool?
    let usageStatus: String
    let usage: AccountUsage?
    let lastGoodUsage: AccountUsage?
    /// "login" | "setup_token" | "api_key" (absent on older cswap versions).
    let credentialKind: String?
    /// Last fetch failure by kind (e.g. "http-403"), when usage is unavailable.
    let usageError: String?
    let organizationUuid: String?

    var id: Int { number }

    /// Identity that survives removing and re-adding the account (its slot
    /// number does not), used to remember the display order.
    var orderKey: String { "\(email)|\(organizationUuid ?? "")" }

    var isLogin: Bool { credentialKind == "login" }
    var isSetupToken: Bool { credentialKind == "setup_token" }
    var isAPIKey: Bool { credentialKind == "api_key" || usageStatus == "api_key" }

    /// Short label for the kind of sign-in, shown on the card.
    var kindLabel: String? {
        switch credentialKind {
        case "setup_token": return "TOKEN"
        case "api_key": return "API KEY"
        default: return nil
        }
    }

    var displayName: String {
        if let alias, !alias.isEmpty { return alias }
        return email
    }

    /// Compact name for the menu bar (alias, or email local part truncated to 12 chars).
    var shortMenuName: String {
        if let alias, !alias.isEmpty { return alias }
        let local = email.split(separator: "@", maxSplits: 1).first.map(String.init) ?? email
        if local.count > 12 {
            return String(local.prefix(11)) + "*"
        }
        return local
    }

    /// Decision-grade usage when present, else the last known reading.
    var shownUsage: AccountUsage? { usage ?? lastGoodUsage }

    /// True when only a last known (older) reading is available.
    var isStale: Bool { usage == nil && lastGoodUsage != nil }

    var isDisabled: Bool { disabled ?? false }

    /// The fullest of the 5h / 7d windows, used for the compact summary.
    var tightestPct: Double? {
        guard let u = shownUsage else { return nil }
        let values = [u.fiveHour?.pct, u.sevenDay?.pct].compactMap { $0 }
        return values.max()
    }

    var statusText: String {
        switch usageStatus {
        case "ok": return ""
        case "token_expired": return "Token expired — Claude Code refreshes it on next use"
        case "api_key": return "API key (no subscription quota)"
        case "keychain_unavailable": return "Keychain unavailable"
        case "relogin_required": return "Login expired. Use the sign-in-again button (person with key) to sign in once more."
        case "foreign_credential": return "Login belongs to another account"
        case "no_credentials": return "No stored credentials"
        default:
            if isSetupToken {
                // Claude Code itself reads usage only for tokens with the
                // user:profile scope; setup-tokens are inference-only.
                return "Usage isn't available for setup-token accounts (the token is inference-only). Switching and using it in Claude Code still work."
            }
            if let usageError { return "Usage unavailable (\(usageError))" }
            return "Usage unavailable"
        }
    }
}

/// Optional cadence metadata for the active Claude account, exposed next to
/// the account list by newer cswap builds. `urgent` comes from poll_policy's
/// plan; `retryNotBefore` is a UTC Unix timestamp when a 429/longer limit
/// forbids the next fetch. Absent on older CLIs, where the app keeps the
/// legacy 60-second check.
struct ClaudeSchedule: Codable, Hashable {
    let urgent: Bool
    let retryNotBefore: Double?
}

struct AccountList: Decodable {
    let activeAccountNumber: Int?
    let accounts: [Account]
    let schedule: ClaudeSchedule?
}

struct CLIErrorEnvelope: Decodable {
    struct Detail: Decodable {
        let type: String?
        let message: String
    }
    let error: Detail
}

struct ChatGPTWindow: Decodable, Hashable, Identifiable {
    let label: String
    let usedPercent: Double
    let windowSeconds: Int?
    let resetsAt: String?

    var id: String { label }
    var resetDate: Date? { resetsAt.flatMap(ISODate.parse) }
}

struct ChatGPTLimit: Decodable, Hashable, Identifiable {
    let name: String
    let allowed: Bool?
    let limitReached: Bool?
    let windows: [ChatGPTWindow]

    var id: String { name }
}

struct ChatGPTCredits: Decodable, Hashable {
    let hasCredits: Bool?
    let unlimited: Bool?
    let balance: String?
}

struct ChatGPTUsage: Decodable, Hashable {
    let email: String?
    let plan: String?
    let limits: [ChatGPTLimit]
    let credits: ChatGPTCredits?
}

struct GeminiBucketGroup: Identifiable, Hashable {
    let name: String
    let buckets: [GeminiBucket]

    var id: String { name }
}

struct GeminiBucket: Decodable, Hashable, Identifiable {
    let modelId: String
    let label: String
    let usedPercent: Double
    let remainingFraction: Double?
    let resetsAt: String?
    let tokenType: String?
    let group: String?
    let window: String?

    var id: String { modelId }
    var resetDate: Date? { resetsAt.flatMap(ISODate.parse) }
}

struct GeminiUsage: Decodable, Hashable {
    let provider: String?
    let email: String?
    let plan: String?
    let projectId: String?
    let buckets: [GeminiBucket]
    /// When this reading was fetched (ISO8601). Inactive saved accounts show a
    /// cached reading, so the card must not present it as current usage.
    let fetchedAt: String?

    var isLegacyGemini: Bool { provider == "gemini" }
    var displayTitle: String { isLegacyGemini ? "Gemini" : "Antigravity" }
    var fetchedDate: Date? { fetchedAt.flatMap(ISODate.parse) }

    /// Buckets grouped by Antigravity model group (empty for ungrouped legacy output).
    var bucketGroups: [GeminiBucketGroup] {
        guard buckets.contains(where: { $0.group != nil }) else { return [] }
        var order: [String] = []
        var byName: [String: [GeminiBucket]] = [:]
        for bucket in buckets {
            let name = bucket.group ?? "Quota"
            if byName[name] == nil { order.append(name) }
            byName[name, default: []].append(bucket)
        }
        return order.map { GeminiBucketGroup(name: $0, buckets: byName[$0] ?? []) }
    }

    /// The group the plain `"gemini"` menu bar source means: the first group
    /// whose name mentions Gemini, else the first group (nil for legacy output).
    var primaryBucketGroup: GeminiBucketGroup? {
        let groups = bucketGroups
        guard !groups.isEmpty else { return nil }
        return groups.first { $0.name.localizedCaseInsensitiveContains("gemini") } ?? groups[0]
    }

    /// Highest used percentage across all buckets.
    var tightestPct: Double? {
        buckets.map(\.usedPercent).max()
    }
}

struct AntigravityAccount: Decodable, Hashable, Identifiable {
    let email: String?
    let active: Bool
    let saved: Bool
    /// Whether `usage` is a cached reading rather than a fresh one. Newer
    /// Python builds report it explicitly; older ones omit it, where only an
    /// inactive account was ever given cached usage.
    let cached: Bool?
    let usage: GeminiUsage?
    let error: String?

    init(
        email: String?, active: Bool, saved: Bool, cached: Bool? = nil,
        usage: GeminiUsage?, error: String?
    ) {
        self.email = email
        self.active = active
        self.saved = saved
        self.cached = cached
        self.usage = usage
        self.error = error
    }

    /// Panel card id; the legacy single-account entry (no email) keeps the old id.
    var id: String { email.map { "antigravity:\($0)" } ?? "gemini" }

    /// The card may call the reading cached only when Python says so; without
    /// the flag, keep the older rule (inactive accounts show cached usage).
    var showsCachedUsage: Bool { cached ?? !active }
}

struct AntigravityAccountList: Decodable {
    let accounts: [AntigravityAccount]
}

enum ISODate {
    private static let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    /// Parses "2026-06-22T23:29:59Z", "...+00:00" and fractional-second
    /// variants (Python may emit microseconds, which the formatter rejects).
    static func parse(_ text: String) -> Date? {
        let cleaned = text.replacingOccurrences(
            of: #"\.\d+"#, with: "", options: .regularExpression
        )
        return formatter.date(from: cleaned)
    }
}
