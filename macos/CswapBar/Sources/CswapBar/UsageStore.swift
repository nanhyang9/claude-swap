import Foundation
import ServiceManagement

/// Holds what the popover shows and refreshes it from cswap in the background.
///
/// The 60-second timer only re-reads cswap's view: cswap's own usage store
/// decides whether any account is actually fetched from Anthropic (every
/// 1–10 minutes depending on the account), so polling here never adds API
/// pressure beyond what `cswap list` itself allows.
///
/// All state is mutated on the main thread: the timer fires on the main run
/// loop, and background work hands its results back with `MainActor.run`.
final class UsageStore: ObservableObject {
    @Published private(set) var accounts: [Account] = []
    @Published private(set) var errorMessage: String?
    @Published private(set) var noticeMessage: String?
    @Published private(set) var lastUpdated: Date?
    @Published private(set) var isLoading = false
    @Published private(set) var busyMessage: String?

    @Published private(set) var chatgpt: ChatGPTUsage?
    @Published private(set) var chatgptError: String?

    @Published private(set) var gemini: GeminiUsage?
    @Published private(set) var geminiError: String?

    @Published var showChatGPT: Bool {
        didSet {
            UserDefaults.standard.set(showChatGPT, forKey: Self.showChatGPTKey)
            if showChatGPT { refresh(forceChatGPT: true) }
        }
    }

    @Published var showGemini: Bool {
        didSet {
            UserDefaults.standard.set(showGemini, forKey: Self.showGeminiKey)
            if showGemini { refresh(forceGemini: true) }
        }
    }

    /// Ordered list of accounts/services shown in the menu bar:
    /// `"claude:active"`, `"claude:<orderKey>"`, `"chatgpt"`, `"gemini"`.
    /// Services with 2+ accounts default to their active account (`"claude:active"`).
    @Published var menuBarSources: [String] {
        didSet {
            UserDefaults.standard.set(menuBarSources, forKey: Self.menuBarSourcesKey)
        }
    }

    @Published var cswapPath: String {
        didSet {
            UserDefaults.standard.set(cswapPath, forKey: CswapCLI.pathDefaultsKey)
        }
    }

    /// Which claude-swap the app runs, for the Settings panel.
    @Published private(set) var cswapDescription: String = ""

    /// Bumped every time the popover opens (the view resets to the overview).
    @Published private(set) var openCount = 0

    func popoverOpened() {
        openCount += 1
        clearMessages()
        refresh()
    }

    /// Display order chosen by dragging, as Account.orderKey values.
    @Published private(set) var accountOrder: [String] =
        UserDefaults.standard.stringArray(forKey: "accountOrder") ?? []

    /// Accounts in the user's order; accounts not placed yet follow, by slot.
    var orderedAccounts: [Account] {
        let rank = Dictionary(
            accountOrder.enumerated().map { ($1, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        return accounts.sorted { a, b in
            switch (rank[a.orderKey], rank[b.orderKey]) {
            case let (x?, y?): return x < y
            case (_?, nil): return true
            case (nil, _?): return false
            case (nil, nil): return a.number < b.number
            }
        }
    }

    /// Move the dragged account to the position of `target`.
    func moveAccount(_ dragged: String, to target: String) {
        guard dragged != target else { return }
        var keys = orderedAccounts.map(\.orderKey)
        guard let from = keys.firstIndex(of: dragged),
              let to = keys.firstIndex(of: target) else { return }
        keys.remove(at: from)
        keys.insert(dragged, at: to)
        // Keep remembered positions of accounts that are currently removed.
        let current = Set(keys)
        accountOrder = keys + accountOrder.filter { !current.contains($0) }
        UserDefaults.standard.set(accountOrder, forKey: "accountOrder")
    }

    static let claudeActiveSource = "claude:active"
    static let chatgptSource = "chatgpt"
    static let geminiSource = "gemini"
    static let defaultMenuBarSources = [claudeActiveSource, chatgptSource, geminiSource]

    static func claudeAccountSource(_ account: Account) -> String {
        "claude:\(account.orderKey)"
    }

    func isMenuBarSourceEnabled(_ key: String) -> Bool {
        menuBarSources.contains(key)
    }

    func setMenuBarSource(_ key: String, enabled: Bool) {
        if enabled {
            if !menuBarSources.contains(key) {
                menuBarSources.append(key)
            }
        } else {
            menuBarSources.removeAll { $0 == key }
        }
    }

    private static let showChatGPTKey = "showChatGPT"
    private static let showGeminiKey = "showGemini"
    private static let menuBarSourcesKey = "menuBarSources"
    private let refreshInterval: TimeInterval = 60
    private let chatgptInterval: TimeInterval = 300
    private let geminiInterval: TimeInterval = 300
    private var lastChatGPTFetch: Date?
    private var lastGeminiFetch: Date?
    private var timer: Timer?

    init() {
        let defaults = UserDefaults.standard
        showChatGPT = defaults.object(forKey: Self.showChatGPTKey) as? Bool ?? true
        showGemini = defaults.object(forKey: Self.showGeminiKey) as? Bool ?? true
        if let saved = defaults.stringArray(forKey: Self.menuBarSourcesKey) {
            menuBarSources = saved
        } else {
            menuBarSources = Self.defaultMenuBarSources
        }
        cswapPath = defaults.string(forKey: CswapCLI.pathDefaultsKey) ?? ""
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: refreshInterval, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    var activeAccount: Account? { accounts.first { $0.active } }

    struct MenuBarSegment: Equatable {
        let provider: ServiceProvider
        let label: String?
        let text: String
    }

    /// Ordered icon+percentage segments for the menu bar built from `menuBarSources`.
    ///
    /// When only one service renders, uses spaced percentages (`"42% · 18%"`).
    /// When two or more render side by side, uses compact percentages (`"42/18%"`).
    var menuBarSegments: [MenuBarSegment] {
        enum Entry {
            case claude(account: Account, isActiveSource: Bool, pcts: [Double])
            case chatgpt(pcts: [Double])
            case gemini(pcts: [Double])
        }

        let byOrderKey = Dictionary(uniqueKeysWithValues: accounts.map { ($0.orderKey, $0) })
        var entries: [Entry] = []
        var seenClaudeKeys: Set<String> = []
        var seenServices: Set<String> = []

        func claudePcts(_ account: Account) -> [Double] {
            guard let u = account.shownUsage else { return [] }
            return [u.fiveHour?.pct, u.sevenDay?.pct].compactMap { $0 }
        }

        for source in menuBarSources {
            if source == Self.claudeActiveSource {
                guard let acc = activeAccount, !seenClaudeKeys.contains(acc.orderKey) else { continue }
                let pcts = claudePcts(acc)
                guard !pcts.isEmpty else { continue }
                seenClaudeKeys.insert(acc.orderKey)
                entries.append(.claude(account: acc, isActiveSource: true, pcts: pcts))
            } else if source.hasPrefix("claude:") {
                let key = String(source.dropFirst("claude:".count))
                guard let acc = byOrderKey[key], !seenClaudeKeys.contains(acc.orderKey) else { continue }
                let pcts = claudePcts(acc)
                guard !pcts.isEmpty else { continue }
                seenClaudeKeys.insert(acc.orderKey)
                entries.append(.claude(account: acc, isActiveSource: false, pcts: pcts))
            } else if source == Self.chatgptSource {
                guard showChatGPT, !seenServices.contains(Self.chatgptSource),
                      let pcts = chatgpt?.primaryWindowPcts, !pcts.isEmpty else { continue }
                seenServices.insert(Self.chatgptSource)
                entries.append(.chatgpt(pcts: pcts))
            } else if source == Self.geminiSource {
                guard showGemini, !seenServices.contains(Self.geminiSource),
                      let usage = gemini, !usage.primaryWindowPcts.isEmpty else { continue }
                seenServices.insert(Self.geminiSource)
                entries.append(.gemini(pcts: usage.primaryWindowPcts))
            }
        }

        guard !entries.isEmpty else { return [] }

        func formatSpaced(_ pcts: [Double]) -> String {
            pcts.map { "\(Int($0.rounded()))%" }.joined(separator: " · ")
        }
        func formatCompact(_ pcts: [Double]) -> String {
            if pcts.count == 1 { return "\(Int(pcts[0].rounded()))%" }
            return pcts.map { "\(Int($0.rounded()))" }.joined(separator: "/") + "%"
        }

        if entries.count == 1 {
            switch entries[0] {
            case let .claude(account, isActiveSource, pcts):
                let label = (isActiveSource || accounts.count < 2) ? nil : account.shortMenuName
                return [MenuBarSegment(provider: .claude, label: label, text: formatSpaced(pcts))]
            case let .chatgpt(pcts):
                return [MenuBarSegment(provider: .chatgpt, label: nil, text: formatSpaced(pcts))]
            case let .gemini(pcts):
                return [MenuBarSegment(provider: .gemini, label: nil, text: formatSpaced(pcts))]
            }
        }

        let claudeCount = entries.reduce(0) { acc, e in
            if case .claude = e { return acc + 1 }
            return acc
        }
        return entries.map { entry in
            switch entry {
            case let .claude(account, isActiveSource, pcts):
                let label = (isActiveSource && claudeCount == 1) ? nil : account.shortMenuName
                return MenuBarSegment(provider: .claude, label: label, text: formatCompact(pcts))
            case let .chatgpt(pcts):
                return MenuBarSegment(provider: .chatgpt, label: nil, text: formatCompact(pcts))
            case let .gemini(pcts):
                return MenuBarSegment(provider: .gemini, label: nil, text: formatCompact(pcts))
            }
        }
    }

    // MARK: - Refresh

    func refresh(forceChatGPT: Bool = false, forceGemini: Bool = false) {
        guard !isLoading else { return }
        isLoading = true
        let wantChatGPT = showChatGPT && (
            forceChatGPT
                || lastChatGPTFetch == nil
                || Date().timeIntervalSince(lastChatGPTFetch ?? .distantPast) >= chatgptInterval
        )
        let wantGemini = showGemini && (
            forceGemini
                || lastGeminiFetch == nil
                || Date().timeIntervalSince(lastGeminiFetch ?? .distantPast) >= geminiInterval
        )
        Task.detached(priority: .utility) {
            let list = Result(catching: { try CswapCLI.listAccounts() })
            let gpt: Result<ChatGPTUsage, Error>? =
                wantChatGPT ? Result(catching: { try CswapCLI.chatgptUsage() }) : nil
            let gem: Result<GeminiUsage, Error>? =
                wantGemini ? Result(catching: { try CswapCLI.geminiUsage() }) : nil
            await MainActor.run {
                self.apply(list: list, chatgpt: gpt, gemini: gem)
            }
        }
    }

    private func apply(
        list: Result<AccountList, Error>,
        chatgpt: Result<ChatGPTUsage, Error>?,
        gemini: Result<GeminiUsage, Error>?
    ) {
        switch list {
        case .success(let result):
            accounts = result.accounts
            errorMessage = nil
            lastUpdated = Date()
        case .failure(let error):
            // Keep the last good list on screen; just report the failure.
            errorMessage = error.localizedDescription
        }
        if let chatgpt {
            lastChatGPTFetch = Date()
            switch chatgpt {
            case .success(let usage):
                self.chatgpt = usage
                chatgptError = nil
            case .failure(let error):
                self.chatgpt = nil
                chatgptError = error.localizedDescription
            }
        }
        if let gemini {
            lastGeminiFetch = Date()
            switch gemini {
            case .success(let usage):
                self.gemini = usage
                geminiError = nil
            case .failure(let error):
                self.gemini = nil
                geminiError = error.localizedDescription
            }
        }
        isLoading = false
    }

    // MARK: - Actions

    func clearMessages() {
        errorMessage = nil
        noticeMessage = nil
    }

    func switchTo(_ account: Account) {
        perform("Switching to \(account.displayName)…",
                success: "Switched to \(account.displayName).") {
            try CswapCLI.switchTo(account.number)
        }
    }

    func switchToBest() {
        perform("Switching to the account with the most quota…",
                success: "Switched to the account with the most quota left.") {
            try CswapCLI.switchBest()
        }
    }

    func removeAccount(_ account: Account) {
        perform("Removing \(account.displayName)…",
                success: "Removed \(account.displayName).") {
            try CswapCLI.removeAccount(account.number)
        }
    }

    func addCurrentLogin(completion: @escaping (Bool) -> Void) {
        perform("Adding the current Claude Code login…", success: "Account saved.",
                completion: completion) {
            try CswapCLI.addCurrentLogin()
        }
    }

    /// Sign in to a Claude account in Terminal (`claude auth login`) and
    /// import it. With `email`, the login page is pre-filled for that account.
    func signInInTerminal(email: String?) {
        clearMessages()
        do {
            // Save the live login of a managed account first: signing in
            // replaces it, and its newest refresh token exists only there.
            try CswapCLI.openLoginInTerminal(email: email, backupCurrent: activeAccount != nil)
            noticeMessage = "Finish signing in in the Terminal window. The account appears here when it's done."
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func perform(
        _ message: String,
        success: String? = nil,
        completion: ((Bool) -> Void)? = nil,
        _ action: @escaping () throws -> Void
    ) {
        guard busyMessage == nil else { return }
        clearMessages()
        busyMessage = message
        Task.detached(priority: .userInitiated) {
            let result = Result(catching: action)
            await MainActor.run {
                self.busyMessage = nil
                switch result {
                case .success:
                    self.noticeMessage = success
                    completion?(true)
                case .failure(let error):
                    self.errorMessage = error.localizedDescription
                    completion?(false)
                }
                self.refresh()
            }
        }
    }

    func describeCswap() {
        Task.detached(priority: .utility) {
            let invocation = CswapCLI.locate()
            let version = invocation == nil ? nil : CswapCLI.version()
            let text: String
            if let invocation {
                text = "\(invocation.summary)" + (version.map { " \($0)" } ?? "")
            } else {
                text = "not found"
            }
            await MainActor.run { self.cswapDescription = text }
        }
    }

    // MARK: - Launch at login

    var launchAtLogin: Bool {
        SMAppService.mainApp.status == .enabled
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        do {
            if enabled {
                try SMAppService.mainApp.register()
            } else {
                try SMAppService.mainApp.unregister()
            }
            objectWillChange.send()
        } catch {
            errorMessage = "Launch at login: \(error.localizedDescription)"
        }
    }
}
