import Foundation
import ServiceManagement

/// Account card expansion overrides that must survive popover content
/// recreation. The active account stays expanded by default.
struct AccountExpansionState {
    private var overrides: [String: Bool] = [:]

    func isExpanded(_ key: String, active: Bool) -> Bool {
        overrides[key] ?? active
    }

    mutating func setExpanded(_ key: String, _ expanded: Bool) {
        overrides[key] = expanded
    }
}

/// Holds what the popover shows and refreshes it from cswap in the background.
///
/// `PollScheduler` owns every automatic deadline (Claude 180s, ChatGPT 300s,
/// Antigravity 600s; Claude 60s while urgent or on a legacy CLI). cswap's usage
/// store still decides whether a call actually reaches Anthropic, so polling
/// never adds API pressure beyond what `cswap list` itself allows.
///
/// All state is mutated on the main thread: the one-shot timer fires on the
/// main run loop, and background work hands its results back with
/// `MainActor.run`.
final class UsageStore: ObservableObject {
    @Published private(set) var accounts: [Account] = []
    @Published private(set) var errorMessage: String?
    @Published private(set) var noticeMessage: String?
    @Published private(set) var lastUpdated: Date?
    @Published private(set) var isLoading = false
    @Published private(set) var busyMessage: String?

    @Published private(set) var chatgpt: ChatGPTUsage?
    @Published private(set) var chatgptError: String?
    /// Last time ChatGPT fetched successfully, kept across a later failure.
    @Published private(set) var chatgptLastSuccess: Date?

    @Published private(set) var antigravityAccounts: [AntigravityAccount] = []
    @Published private(set) var geminiError: String?
    /// Last time Antigravity fetched successfully, kept across a later failure.
    @Published private(set) var geminiLastSuccess: Date?

    /// Accounts Orca offers for new agents, and the one it currently selects.
    @Published private var orcaSnapshot: OrcaAccounts.Snapshot?

    /// The live account owns the menu bar by default: an inactive saved
    /// account's cached reading must not look like current usage.
    var gemini: GeminiUsage? {
        Self.preferredGeminiUsage(in: antigravityAccounts)
    }

    static func preferredGeminiUsage(in accounts: [AntigravityAccount]) -> GeminiUsage? {
        accounts.first(where: { $0.active })?.usage
    }

    func orcaAccount(forEmail email: String?) -> OrcaAccounts.Account? {
        guard let orcaSnapshot, let email else { return nil }
        let matches = orcaSnapshot.accounts.filter { $0.matches(email: email) }
        return matches.count == 1 ? matches[0] : nil
    }

    func isOrcaSelected(email: String?) -> Bool {
        guard let account = orcaAccount(forEmail: email) else { return false }
        return orcaSnapshot?.isSelected(id: account.id) ?? false
    }

    /// Orca chat's Antigravity sign-in, when Orca reported it.
    var orcaChatAuth: OrcaAccounts.Snapshot.ChatAuth? {
        orcaSnapshot?.chatAuth
    }

    /// Antigravity model groups folded in every account card, by group name.
    @Published private(set) var collapsedAntigravityGroups: [String]

    func isAntigravityGroupCollapsed(_ name: String) -> Bool {
        collapsedAntigravityGroups.contains(name)
    }

    func toggleAntigravityGroup(_ name: String) {
        if let index = collapsedAntigravityGroups.firstIndex(of: name) {
            collapsedAntigravityGroups.remove(at: index)
        } else {
            collapsedAntigravityGroups.append(name)
        }
        UserDefaults.standard.set(
            collapsedAntigravityGroups, forKey: Self.collapsedAntigravityGroupsKey
        )
    }

    @Published var showChatGPT: Bool {
        didSet {
            UserDefaults.standard.set(showChatGPT, forKey: Self.showChatGPTKey)
            scheduler.setEnabled(.chatgpt, showChatGPT)
        }
    }

    @Published var showGemini: Bool {
        didSet {
            UserDefaults.standard.set(showGemini, forKey: Self.showGeminiKey)
            scheduler.setEnabled(.antigravity, showGemini)
            if showGemini { refreshOrcaAccounts() } else { clearOrcaState() }
        }
    }

    /// Ordered list of accounts/services shown in the menu bar:
    /// `"claude:active"`, `"claude:<orderKey>"`, `"chatgpt"`, `"gemini"`, and
    /// `"gemini:<group name>"` for Antigravity groups other than the primary.
    /// Services with 2+ accounts default to their active account (`"claude:active"`).
    /// The order is also the menu bar's left-to-right order.
    @Published var menuBarSources: [String] {
        didSet {
            UserDefaults.standard.set(menuBarSources, forKey: Self.menuBarSourcesKey)
        }
    }

    /// Windows hidden per source, stored as `"<source>#<window name>"` tokens.
    /// Tokens are only composed and compared, never parsed; nothing hidden
    /// means every window is shown, so existing menu bars are unchanged.
    @Published var menuBarHiddenWindows: [String] {
        didSet {
            UserDefaults.standard.set(menuBarHiddenWindows, forKey: Self.menuBarHiddenWindowsKey)
        }
    }

    /// Gap in points between neighboring items in the menu bar.
    @Published var menuBarSpacing: Int {
        didSet {
            UserDefaults.standard.set(menuBarSpacing, forKey: Self.menuBarSpacingKey)
        }
    }

    static let menuBarSpacingOptions = [4, 6, 8, 10, 12, 14, 16]

    @Published var cswapPath: String {
        didSet {
            guard oldValue != cswapPath else { return }
            UserDefaults.standard.set(cswapPath, forKey: CswapCLI.pathDefaultsKey)
            scheduler.invalidate(Set(Provider.allCases))
        }
    }

    /// Which claude-swap the app runs, for the Settings panel.
    @Published private(set) var cswapDescription: String = ""

    /// Bumped every time the popover opens (the view resets to the overview).
    @Published private(set) var openCount = 0

    /// Card expansion choices that outlive the popover's hosting view.
    @Published private var accountExpansion = AccountExpansionState()

    func isAccountExpanded(_ account: Account) -> Bool {
        accountExpansion.isExpanded(account.orderKey, active: account.active)
    }

    func setAccountExpanded(_ account: Account, _ expanded: Bool) {
        accountExpansion.setExpanded(account.orderKey, expanded)
    }

    func isAntigravityExpanded(_ account: AntigravityAccount) -> Bool {
        accountExpansion.isExpanded(account.id, active: account.active)
    }

    func setAntigravityExpanded(_ account: AntigravityAccount, _ expanded: Bool) {
        accountExpansion.setExpanded(account.id, expanded)
    }

    /// The single ChatGPT account is always the active one, so it starts open.
    var chatgptExpanded: Bool {
        get { accountExpansion.isExpanded(Self.chatgptSource, active: true) }
        set { accountExpansion.setExpanded(Self.chatgptSource, newValue) }
    }

    func popoverOpened() {
        openCount += 1
        clearMessages()
        // Claude always, services already due, and Antigravity while a
        // Terminal sign-in is recent. No extra repeating timer for sign-in.
        let signInPending = antigravitySignInUntil.map { Date() < $0 } ?? false
        var providers: Set<Provider> = [.claude]
        providers.formUnion(scheduler.dueProviders(at: Date()))
        if signInPending { providers.insert(.antigravity) }
        scheduler.request(providers, force: true)
        if showGemini { refreshOrcaAccounts() }
    }

    /// Until when popover opens re-read Antigravity accounts (set by a sign-in).
    private var antigravitySignInUntil: Date?

    // MARK: - Orca agent accounts

    /// Reads Orca only when the panel opens (or the user refreshes), never on
    /// an automatic timer and never while the panel is closed.
    private func refreshOrcaAccounts() {
        guard showGemini, busyMessage == nil else { return }
        guard orca.isInstalled else {
            clearOrcaState()
            return
        }
        guard !orcaQueryInFlight else { return }
        orcaQueryInFlight = true
        orcaQueryGeneration += 1
        let generation = orcaQueryGeneration
        let orca = self.orca
        Task.detached(priority: .utility) {
            let result = Result { try orca.list() }
            await MainActor.run {
                self.finishOrcaQuery(result, generation: generation)
            }
        }
    }

    private func finishOrcaQuery(
        _ result: Result<OrcaAccounts.Snapshot, Error>, generation: Int
    ) {
        guard generation == orcaQueryGeneration else { return }
        orcaQueryInFlight = false
        switch result {
        case .success(let snapshot):
            applyOrcaSnapshot(snapshot)
        case .failure:
            clearOrcaState()
        }
    }

    private func applyOrcaSnapshot(_ snapshot: OrcaAccounts.Snapshot) {
        orcaQueryGeneration += 1
        orcaQueryInFlight = false
        if showGemini { orcaSnapshot = snapshot }
    }

    private func clearOrcaState() {
        orcaQueryGeneration += 1
        orcaQueryInFlight = false
        orcaSnapshot = nil
    }

    /// Panel card order chosen by dragging: Account.orderKey values, plus
    /// `chatgptSource` / `geminiSource` for those cards. The stored name
    /// predates the service cards, so saved account orders still apply.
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

    /// One draggable card in the panel.
    enum PanelCard: Identifiable {
        case account(Account)
        case chatgpt
        case antigravity(AntigravityAccount)
        /// Shown when the account list is empty: one error/loading card.
        case gemini

        var id: String {
            switch self {
            case .account(let account): return account.orderKey
            case .chatgpt: return UsageStore.chatgptSource
            case .antigravity(let account): return account.id
            case .gemini: return UsageStore.geminiSource
            }
        }
    }

    /// Cards in the user's order; cards not placed yet follow in the default
    /// order (accounts by slot, then ChatGPT, then Antigravity).
    var orderedCards: [PanelCard] {
        var cards = accounts.sorted { $0.number < $1.number }.map(PanelCard.account)
        if showChatGPT { cards.append(.chatgpt) }
        if showGemini {
            if antigravityAccounts.isEmpty {
                cards.append(.gemini)
            } else {
                cards.append(contentsOf: antigravityAccounts.map(PanelCard.antigravity))
            }
        }
        let rank = Dictionary(
            accountOrder.enumerated().map { ($1, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        func storedRank(_ id: String) -> Int? {
            rank[id] ?? (id.hasPrefix("antigravity:") ? rank[UsageStore.geminiSource] : nil)
        }
        return cards.enumerated().sorted { a, b in
            (storedRank(a.element.id) ?? Int.max, a.offset)
                < (storedRank(b.element.id) ?? Int.max, b.offset)
        }.map(\.element)
    }

    /// Move the dragged card to the position of `target`.
    func moveCard(_ dragged: String, to target: String) {
        guard dragged != target else { return }
        var keys = orderedCards.map(\.id)
        guard let from = keys.firstIndex(of: dragged),
              let to = keys.firstIndex(of: target) else { return }
        keys.remove(at: from)
        keys.insert(dragged, at: to)
        // Keep remembered positions of cards that are currently removed or hidden.
        let current = Set(keys)
        accountOrder = keys + accountOrder.filter { !current.contains($0) }
        UserDefaults.standard.set(accountOrder, forKey: "accountOrder")
    }

    /// Move a menu bar source in front of `target`, keeping every other key
    /// (including keys that are not on screen right now) in the list.
    func moveMenuBarSource(_ dragged: String, to target: String) {
        guard dragged != target else { return }
        var keys = menuBarSources
        guard let from = keys.firstIndex(of: dragged),
              let to = keys.firstIndex(of: target) else { return }
        keys.remove(at: from)
        keys.insert(dragged, at: to)
        menuBarSources = keys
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
    private static let collapsedAntigravityGroupsKey = "antigravityCollapsedGroups"
    private static let menuBarSourcesKey = "menuBarSources"
    private static let menuBarHiddenWindowsKey = "menuBarHiddenWindows"
    private static let menuBarSpacingKey = "menuBarSpacing"

    /// Single owner of every automatic refresh deadline.
    private let scheduler: PollScheduler
    /// A change clicked while a fetch is still running waits for that fetch
    /// instead of starting a second cswap process.
    private var pendingChange: (() -> Void)?

    private let orca: OrcaAccounts
    /// Ignore old list responses after switching or disabling Antigravity.
    private var orcaQueryGeneration = 0
    private var orcaQueryInFlight = false

    init(orca: OrcaAccounts = OrcaAccounts()) {
        self.orca = orca
        let defaults = UserDefaults.standard
        let chatgptOn = defaults.object(forKey: Self.showChatGPTKey) as? Bool ?? true
        let geminiOn = defaults.object(forKey: Self.showGeminiKey) as? Bool ?? true
        showChatGPT = chatgptOn
        showGemini = geminiOn
        if let saved = defaults.stringArray(forKey: Self.menuBarSourcesKey) {
            menuBarSources = saved
        } else {
            menuBarSources = Self.defaultMenuBarSources
        }
        menuBarHiddenWindows = defaults.stringArray(forKey: Self.menuBarHiddenWindowsKey) ?? []
        menuBarSpacing = defaults.object(forKey: Self.menuBarSpacingKey) as? Int ?? 8
        cswapPath = defaults.string(forKey: CswapCLI.pathDefaultsKey) ?? ""
        collapsedAntigravityGroups =
            defaults.stringArray(forKey: Self.collapsedAntigravityGroupsKey) ?? []

        var enabled: Set<Provider> = [.claude]
        if chatgptOn { enabled.insert(.chatgpt) }
        if geminiOn { enabled.insert(.antigravity) }
        scheduler = PollScheduler(enabled: enabled)
        scheduler.onFetch = { [weak self] batch in self?.fetch(batch) }
        scheduler.start()
    }

    var activeAccount: Account? { accounts.first { $0.active } }

    struct MenuBarSegment: Equatable {
        let provider: ServiceProvider
        let label: String?
        let text: String
    }

    /// One row the Settings panel and the menu bar both render. Building it
    /// once keeps both places on the same definition: source key, provider,
    /// title, and the per-window values.
    struct MenuBarItem: Identifiable {
        struct Window: Hashable {
            let name: String
            let pct: Double
        }

        let key: String
        /// Deduplicates the menu bar (both Claude keys of one account share it).
        let identity: String
        let provider: ServiceProvider
        let title: String
        let windows: [Window]
        /// Window names offered in Settings; empty for legacy Gemini output.
        let windowNames: [String]
        /// Fixed menu bar label for non-primary Antigravity groups.
        let label: String?
        let claudeAccount: Account?
        let isActiveClaudeSource: Bool

        var id: String { key }
    }

    /// Settings rows: enabled items first in menu bar order, disabled below.
    var menuBarSettingsItems: [MenuBarItem] {
        let items = definedMenuBarItems
        let rank = Dictionary(
            menuBarSources.enumerated().map { ($1, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        let enabled = items.filter { rank[$0.key] != nil }
            .sorted { (rank[$0.key] ?? 0) < (rank[$1.key] ?? 0) }
        let disabled = items.filter { rank[$0.key] == nil }
        return enabled + disabled
    }

    private var definedMenuBarItems: [MenuBarItem] {
        var items: [MenuBarItem] = []
        let ordered = orderedAccounts

        if ordered.count >= 2 {
            let hint = activeAccount.map { " (\($0.shortMenuName))" } ?? ""
            items.append(claudeItem(
                key: Self.claudeActiveSource,
                account: activeAccount,
                title: "Claude — Active\(hint)",
                isActiveSource: true
            ))
            for account in ordered {
                items.append(claudeItem(
                    key: Self.claudeAccountSource(account),
                    account: account,
                    title: "Claude — \(account.displayName)",
                    isActiveSource: false
                ))
            }
        } else if let only = ordered.first {
            let key = enabledClaudeKey(for: only)
            items.append(claudeItem(
                key: key,
                account: only,
                title: "Claude — \(only.displayName)",
                isActiveSource: key == Self.claudeActiveSource
            ))
        } else {
            items.append(claudeItem(
                key: Self.claudeActiveSource,
                account: nil,
                title: "Claude — Active",
                isActiveSource: true
            ))
        }

        if showChatGPT {
            items.append(chatgptItem(key: Self.chatgptSource))
        }

        if showGemini {
            if let usage = gemini {
                if let primary = usage.primaryBucketGroup {
                    items.append(geminiItem(
                        key: Self.geminiSource, usage: usage, group: primary, isPrimary: true
                    ))
                    for group in usage.bucketGroups where group.name != primary.name {
                        items.append(geminiItem(
                            key: "gemini:\(group.name)",
                            usage: usage,
                            group: group,
                            isPrimary: false
                        ))
                    }
                } else {
                    items.append(geminiItem(
                        key: Self.geminiSource, usage: usage, group: nil, isPrimary: true
                    ))
                }
            } else {
                items.append(MenuBarItem(
                    key: Self.geminiSource,
                    identity: Self.geminiSource,
                    provider: .gemini,
                    title: "Antigravity (Gemini)",
                    windows: [],
                    windowNames: ["5h", "7d"],
                    label: nil,
                    claudeAccount: nil,
                    isActiveClaudeSource: false
                ))
            }
        }

        return items
    }

    /// With one account, the single row follows whichever Claude key is on
    /// first in the menu bar (that is the key the segment will use).
    private func enabledClaudeKey(for account: Account) -> String {
        let keys = [Self.claudeActiveSource, Self.claudeAccountSource(account)]
        return menuBarSources.first { keys.contains($0) } ?? Self.claudeActiveSource
    }

    private func claudeItem(
        key: String, account: Account?, title: String, isActiveSource: Bool
    ) -> MenuBarItem {
        var windows: [MenuBarItem.Window] = []
        if let fiveHour = account?.shownUsage?.fiveHour {
            windows.append(MenuBarItem.Window(name: "5h", pct: fiveHour.pct))
        }
        if let sevenDay = account?.shownUsage?.sevenDay {
            windows.append(MenuBarItem.Window(name: "7d", pct: sevenDay.pct))
        }
        return MenuBarItem(
            key: key,
            identity: account?.orderKey ?? key,
            provider: .claude,
            title: title,
            windows: windows,
            windowNames: ["5h", "7d"],
            label: nil,
            claudeAccount: account,
            isActiveClaudeSource: isActiveSource
        )
    }

    private func chatgptItem(key: String) -> MenuBarItem {
        var windows: [MenuBarItem.Window] = []
        if let limit = chatgpt?.limits.first {
            windows = limit.windows.prefix(2).map {
                MenuBarItem.Window(name: $0.label, pct: $0.usedPercent)
            }
        }
        return MenuBarItem(
            key: key,
            identity: Self.chatgptSource,
            provider: .chatgpt,
            title: chatgpt?.email.map { "ChatGPT (\($0))" } ?? "ChatGPT (Codex)",
            windows: windows,
            windowNames: windows.isEmpty ? ["5h", "7d"] : windows.map(\.name),
            label: nil,
            claudeAccount: nil,
            isActiveClaudeSource: false
        )
    }

    private func geminiItem(
        key: String, usage: GeminiUsage, group: GeminiBucketGroup?, isPrimary: Bool
    ) -> MenuBarItem {
        let email = usage.email.map { " (\($0))" } ?? ""
        let windows: [MenuBarItem.Window]
        let windowNames: [String]
        let title: String
        let label: String?

        if let group {
            windows = group.buckets.prefix(2).map {
                MenuBarItem.Window(name: $0.label, pct: $0.usedPercent)
            }
            windowNames = windows.isEmpty ? ["5h", "7d"] : windows.map(\.name)
            title = "Antigravity — \(group.name)\(email)"
            label = isPrimary ? nil : (
                group.name.localizedCaseInsensitiveContains("claude")
                    ? "C·GPT"
                    : String(group.name.prefix(8))
            )
        } else {
            // Legacy Gemini CLI output: one tightest value, no window choice.
            windows = usage.tightestPct.map {
                [MenuBarItem.Window(name: "quota", pct: $0)]
            } ?? []
            windowNames = []
            title = "\(usage.displayTitle)\(email)"
            label = nil
        }

        return MenuBarItem(
            key: key,
            identity: key,
            provider: .gemini,
            title: title,
            windows: windows,
            windowNames: windowNames,
            label: label,
            claudeAccount: nil,
            isActiveClaudeSource: false
        )
    }

    /// Resolve one `menuBarSources` key to the item it shows right now.
    private func menuBarItem(for source: String) -> MenuBarItem? {
        if source == Self.claudeActiveSource {
            guard let account = activeAccount else { return nil }
            return claudeItem(
                key: source,
                account: account,
                title: "Claude — Active (\(account.shortMenuName))",
                isActiveSource: true
            )
        }
        if source.hasPrefix("claude:") {
            let orderKey = String(source.dropFirst("claude:".count))
            guard let account = accounts.first(where: { $0.orderKey == orderKey }) else { return nil }
            return claudeItem(
                key: source,
                account: account,
                title: "Claude — \(account.displayName)",
                isActiveSource: false
            )
        }
        if source == Self.chatgptSource {
            guard showChatGPT else { return nil }
            return chatgptItem(key: source)
        }
        if source == Self.geminiSource {
            guard showGemini, let usage = gemini else { return nil }
            return geminiItem(
                key: source, usage: usage, group: usage.primaryBucketGroup, isPrimary: true
            )
        }
        if source.hasPrefix("gemini:") {
            guard showGemini, let usage = gemini else { return nil }
            let name = String(source.dropFirst("gemini:".count))
            guard let group = usage.bucketGroups.first(where: { $0.name == name }) else { return nil }
            return geminiItem(key: source, usage: usage, group: group, isPrimary: false)
        }
        return nil
    }

    private static func hiddenWindowToken(_ source: String, _ name: String) -> String {
        "\(source)#\(name)"
    }

    func isWindowVisible(_ source: String, _ name: String) -> Bool {
        !menuBarHiddenWindows.contains(Self.hiddenWindowToken(source, name))
    }

    func setWindowVisible(_ source: String, _ name: String, visible: Bool) {
        let token = Self.hiddenWindowToken(source, name)
        if visible {
            menuBarHiddenWindows.removeAll { $0 == token }
        } else if !menuBarHiddenWindows.contains(token) {
            menuBarHiddenWindows.append(token)
        }
    }

    private func visiblePcts(for item: MenuBarItem) -> [Double] {
        item.windows
            .filter { item.windowNames.isEmpty || isWindowVisible(item.key, $0.name) }
            .map(\.pct)
    }

    /// Ordered icon+percentage segments for the menu bar built from `menuBarSources`.
    ///
    /// When only one service renders, uses spaced percentages (`"42% · 18%"`).
    /// When two or more render side by side, uses compact percentages (`"42/18%"`).
    var menuBarSegments: [MenuBarSegment] {
        struct Entry {
            let item: MenuBarItem
            let pcts: [Double]
        }

        var entries: [Entry] = []
        var seenIdentities: Set<String> = []

        for source in menuBarSources {
            guard let item = menuBarItem(for: source) else { continue }
            // The first enabled key for an identity (for example both Claude
            // keys of one account) decides the windows, even when it hides
            // every one of them.
            guard !seenIdentities.contains(item.identity) else { continue }
            seenIdentities.insert(item.identity)
            let pcts = visiblePcts(for: item)
            guard !pcts.isEmpty else { continue }
            entries.append(Entry(item: item, pcts: pcts))
        }

        guard !entries.isEmpty else { return [] }

        func formatSpaced(_ pcts: [Double]) -> String {
            pcts.map { "\(Int($0.rounded()))%" }.joined(separator: " · ")
        }
        func formatCompact(_ pcts: [Double]) -> String {
            if pcts.count == 1 { return "\(Int(pcts[0].rounded()))%" }
            return pcts.map { "\(Int($0.rounded()))" }.joined(separator: "/") + "%"
        }

        let single = entries.count == 1
        let claudeCount = entries.filter { $0.item.provider == .claude }.count

        return entries.map { entry in
            let item = entry.item
            let label: String?
            if item.provider == .claude, let account = item.claudeAccount {
                if single {
                    label = (item.isActiveClaudeSource || accounts.count < 2)
                        ? nil : account.shortMenuName
                } else {
                    label = (item.isActiveClaudeSource && claudeCount == 1)
                        ? nil : account.shortMenuName
                }
            } else {
                label = item.label
            }
            return MenuBarSegment(
                provider: item.provider,
                label: label,
                text: single ? formatSpaced(entry.pcts) : formatCompact(entry.pcts)
            )
        }
    }

    // MARK: - Refresh

    /// Manual refresh from the panel: enabled services only, immediately.
    /// The two flags keep the old view call sites working.
    func refresh(forceChatGPT: Bool = false, forceGemini: Bool = false) {
        var providers: Set<Provider> = [.claude]
        if showChatGPT { providers.insert(.chatgpt) }
        if showGemini { providers.insert(.antigravity) }
        let force = forceChatGPT || forceGemini
        scheduler.request(providers, force: force)
        if forceGemini { refreshOrcaAccounts() }
    }

    /// Screen lock/sleep signals from `ActivityMonitor`. Automatic polls stay
    /// cancelled while any reason remains; a fetch already running finishes.
    func blockPolling(_ reason: PollBlockReason) {
        scheduler.block(reason)
    }

    func unblockPolling(_ reason: PollBlockReason) {
        scheduler.unblock(reason)
    }

    /// Cancels the timer and stops scheduling at app termination.
    func shutdownPolling() {
        scheduler.shutdown()
    }

    private func fetch(_ batch: PollBatch) {
        isLoading = true
        Task.detached(priority: .utility) {
            let results = CswapCLI.snapshot(batch.providers)
            await MainActor.run {
                self.finish(batch, results: results)
            }
        }
    }

    private func finish(
        _ batch: PollBatch,
        results: [Provider: Result<ProviderPayload, Error>]
    ) {
        isLoading = false
        let now = Date()
        var outcomes: [Provider: PollResult] = [:]
        for provider in batch.providers {
            switch results[provider] {
            case .success(let payload):
                outcomes[provider] = PollResult(
                    succeeded: true, schedule: payload.schedule
                )
            case .failure, .none:
                outcomes[provider] = PollResult(succeeded: false)
            }
        }

        let accepted = scheduler.complete(batch: batch, results: outcomes, at: now)
        for provider in batch.providers where accepted.contains(provider) {
            guard let result = results[provider] else { continue }
            apply(provider, result, at: now)
        }

        // A change clicked during this fetch waited for it; run it now.
        if let change = pendingChange {
            pendingChange = nil
            change()
        }
    }

    private func apply(
        _ provider: Provider,
        _ result: Result<ProviderPayload, Error>,
        at date: Date
    ) {
        switch (provider, result) {
        case (.claude, .success(.claude(let list))):
            accounts = list.accounts
            errorMessage = nil
            lastUpdated = date
        case (.claude, .failure(let error)):
            // The active account may have changed since the last successful list.
            accounts = []
            errorMessage = error.localizedDescription
        case (.chatgpt, .success(.chatgpt(let usage))):
            chatgpt = usage
            chatgptError = nil
            chatgptLastSuccess = date
        case (.chatgpt, .failure(let error)):
            // Clear the data so a removed login cannot linger; keep the time
            // of the last successful fetch to distinguish it from this error.
            chatgpt = nil
            chatgptError = error.localizedDescription
        case (.antigravity, .success(.antigravity(let list))):
            antigravityAccounts = list.accounts
            geminiError = nil
            geminiLastSuccess = date
        case (.antigravity, .failure(let error)):
            // A deleted account must not reappear from the previous response.
            antigravityAccounts = []
            geminiError = error.localizedDescription
        default:
            break
        }
    }

    // MARK: - Actions

    func clearMessages() {
        errorMessage = nil
        noticeMessage = nil
    }

    func switchTo(_ account: Account) {
        perform("Switching to \(account.displayName)…",
                success: "Switched to \(account.displayName).", refresh: [.claude]) {
            try CswapCLI.switchTo(account.number)
        }
    }

    func switchToBest() {
        perform("Switching to the account with the most quota…",
                success: "Switched to the account with the most quota left.",
                refresh: [.claude]) {
            try CswapCLI.switchBest()
        }
    }

    /// Changes the account Orca uses for new agents. The command runs through
    /// the same serialized change path as the other account actions.
    func switchOrcaAccount(to email: String, expectedID: String) {
        guard busyMessage == nil, showGemini else { return }
        orcaQueryGeneration += 1
        orcaQueryInFlight = false
        perform("Switching Orca and the shared agy login…",
                success: "Orca selection and agy login verified. Existing chats may keep their previous login.",
                completion: { [weak self] succeeded in
                    // On failure both views must show what actually happened:
                    // the cswap refresh below, and a fresh Orca list here.
                    if !succeeded { self?.refreshOrcaAccounts() }
                },
                refresh: [.antigravity],
                onResult: { [weak self] snapshot in
                    self?.applyOrcaSnapshot(snapshot)
                }) {
            try self.orca.select(expectedID: expectedID, email: email)
        }
    }

    func removeAccount(_ account: Account) {
        perform("Removing \(account.displayName)…",
                success: "Removed \(account.displayName).", refresh: [.claude],
                onSuccess: { [weak self] in
                    self?.accounts.removeAll { $0.orderKey == account.orderKey }
                }) {
            try CswapCLI.removeAccount(account.number)
        }
    }

    func removeAntigravityAccount(_ email: String) {
        perform("Removing \(email)…", success: "Removed \(email).",
                refresh: [.antigravity],
                onSuccess: { [weak self] in
                    self?.antigravityAccounts.removeAll { $0.email == email }
                }) {
            try CswapCLI.removeAntigravityAccount(email)
        }
    }

    func addCurrentLogin(completion: @escaping (Bool) -> Void) {
        perform("Adding the current Claude Code login…", success: "Account saved.",
                completion: completion, refresh: [.claude]) {
            try CswapCLI.addCurrentLogin()
        }
    }

    func signInAntigravityInTerminal() {
        clearMessages()
        do {
            try CswapCLI.openAntigravityLoginInTerminal()
            antigravitySignInUntil = Date().addingTimeInterval(600)
            noticeMessage = "Finish signing in in the Terminal window. The Antigravity account appears here when it's done."
        } catch {
            errorMessage = error.localizedDescription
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

    private func perform<T>(
        _ message: String,
        success: String? = nil,
        completion: ((Bool) -> Void)? = nil,
        refresh providers: Set<Provider> = [.claude],
        onSuccess: (() -> Void)? = nil,
        onResult: ((T) -> Void)? = nil,
        _ action: @escaping () throws -> T
    ) {
        guard busyMessage == nil else { return }
        clearMessages()
        busyMessage = message
        // Changes and fetches are serialized: no batch starts while the
        // change runs, and responses started before it are discarded.
        scheduler.beginChange(invalidating: providers)

        let run = { [weak self] in
            guard let self else { return }
            Task.detached(priority: .userInitiated) {
                let result = Result(catching: action)
                await MainActor.run {
                    self.busyMessage = nil
                    switch result {
                    case .success(let value):
                        onSuccess?()
                        onResult?(value)
                        self.noticeMessage = success
                        completion?(true)
                    case .failure(let error):
                        self.errorMessage = error.localizedDescription
                        completion?(false)
                    }
                    self.scheduler.request(providers, force: true)
                    self.scheduler.endChange()
                }
            }
        }

        if scheduler.isFetching {
            pendingChange = run
        } else {
            run()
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
