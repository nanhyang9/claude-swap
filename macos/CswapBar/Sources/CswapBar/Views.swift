import AppKit
import SwiftUI
import UniformTypeIdentifiers

// MARK: - Navigation

/// Which account a sign-in flow acts on.
enum AccountTarget: Equatable {
    /// A new account is added.
    case new
    /// An existing account is signed in again (same slot when it is a login).
    case renew(number: Int, email: String, name: String, kind: String?)
}

enum Panel: Equatable {
    case usage
    case settings
    case account(AccountTarget)
}

// MARK: - Popover

struct ContentView: View {
    @EnvironmentObject private var store: UsageStore
    @State private var panel: Panel = .usage
    /// Id of the card being dragged, while a drag is in progress.
    @State private var draggingKey: String?

    var body: some View {
        VStack(spacing: 0) {
            header
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
            Divider()
            // The middle scrolls once it would outgrow the screen, so the
            // header (with Refresh, Settings, Quit) always stays visible.
            FittingScrollView(maxHeight: Self.maxContentHeight) {
                Group {
                    switch panel {
                    case .usage:
                        usagePanel
                    case .settings:
                        SettingsPanel(done: { show(.usage) })
                    case .account(let target):
                        AccountPanel(target: target, finished: { show(.usage, keepMessages: true) })
                    }
                }
                .padding(14)
            }
            if panel == .usage {
                Divider()
                footer
                    .padding(.horizontal, 14)
                    .padding(.vertical, 9)
            }
        }
        .frame(width: 380)
        .onChange(of: store.openCount) { _ in
            // Every time the popover opens, start from the usage overview.
            panel = .usage
            draggingKey = nil
        }
    }

    private func show(_ next: Panel, keepMessages: Bool = false) {
        if !keepMessages { store.clearMessages() }
        withAnimation(.easeInOut(duration: 0.15)) { panel = next }
    }

    /// Screen height minus room for the menu bar, header and footer.
    private static var maxContentHeight: CGFloat {
        let screen = NSScreen.main?.visibleFrame.height ?? 800
        return max(280, screen - 170)
    }

    // MARK: Header / footer

    private var header: some View {
        HStack(spacing: 8) {
            if panel != .usage {
                Button {
                    show(.usage)
                } label: {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 13, weight: .semibold))
                        .frame(width: 22, height: 22)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.borderless)
                .help("Back")
                .keyboardShortcut(.cancelAction)
            } else {
                Image(systemName: "chart.bar.xaxis")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(Theme.activeAccent)
            }
            Text(verbatim: title)
                .font(.system(size: 14, weight: .semibold))
                .lineLimit(1)
                .truncationMode(.middle)
            Spacer(minLength: 6)
            if store.isLoading {
                ProgressView().controlSize(.small)
            } else if let updated = store.lastUpdated, panel == .usage {
                (Text(updated, style: .relative) + Text(" ago"))
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            HStack(spacing: 12) {
                Button {
                    store.refresh(forceChatGPT: true, forceGemini: true)
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .help("Refresh (Claude usage is still paced by cswap)")
                Button {
                    show(panel == .settings ? .usage : .settings)
                } label: {
                    Image(systemName: "gearshape")
                }
                .help("Settings")
                Button {
                    NSApplication.shared.terminate(nil)
                } label: {
                    Image(systemName: "power")
                }
                .help("Quit Claude Swap")
            }
            .buttonStyle(.borderless)
            .font(.system(size: 12))
            .padding(.leading, 4)
        }
    }

    private var title: String {
        switch panel {
        case .usage: return "Claude Swap"
        case .settings: return "Settings"
        case .account(.new): return "Add an account"
        case .account(.renew(_, _, let name, _)): return "Sign in again: \(name)"
        }
    }

    private var footer: some View {
        HStack(spacing: 14) {
            Button {
                show(.account(.new))
            } label: {
                Label("Add account", systemImage: "plus.circle")
            }
            .help("Add another Claude or Antigravity account")
            Spacer()
            Button {
                store.switchToBest()
            } label: {
                Label("Switch to best", systemImage: "arrow.triangle.swap")
            }
            .help("Switch to the account with the most quota left")
            .disabled(store.busyMessage != nil || store.accounts.count < 2)
        }
        .buttonStyle(.borderless)
        .font(.system(size: 12))
    }

    // MARK: Usage panel

    private var usagePanel: some View {
        VStack(alignment: .leading, spacing: 10) {
            StatusMessages()
            cards
        }
    }

    private var cards: some View {
        VStack(spacing: 8) {
            if store.accounts.isEmpty {
                Text(verbatim: store.isLoading
                     ? "Loading…"
                     : "No accounts yet. Click Add account to add one.")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .card()
            }
            ForEach(store.orderedCards) { card in
                // Drag a card onto another to reorder (the order is kept in
                // this app only; cswap's slot numbers are unchanged).
                cardView(card)
                    .opacity(draggingKey == card.id ? 0.45 : 1)
                    .onDrag {
                        draggingKey = card.id
                        return NSItemProvider(object: card.id as NSString)
                    }
                    .onDrop(
                        of: [UTType.text],
                        delegate: CardDropDelegate(
                            target: card.id,
                            dragging: $draggingKey,
                            move: { store.moveCard($0, to: $1) }
                        )
                    )
            }
        }
        // A drop between or below the cards still ends the drag.
        .onDrop(of: [UTType.text], isTargeted: nil) { _ in
            draggingKey = nil
            return true
        }
    }

    @ViewBuilder
    private func cardView(_ card: UsageStore.PanelCard) -> some View {
        switch card {
        case .account(let account):
            AccountCard(
                account: account,
                expanded: binding(for: account),
                actionsDisabled: store.busyMessage != nil,
                onSwitch: { store.switchTo(account) },
                onRenew: {
                    show(.account(.renew(
                        number: account.number,
                        email: account.email,
                        name: account.displayName,
                        kind: account.credentialKind
                    )))
                },
                onRemove: { store.removeAccount(account) }
            )
        case .chatgpt:
            ChatGPTCard(
                usage: store.chatgpt,
                expanded: $store.chatgptExpanded,
                error: store.chatgptError,
                lastSuccess: store.chatgptLastSuccess
            )
        case .antigravity(let account):
            let orcaAccount = store.orcaAccount(forEmail: account.email)
            let orcaSelected = store.isOrcaSelected(email: account.email)
            GeminiCard(
                usage: account.usage,
                expanded: binding(for: account),
                error: account.error,
                email: account.email,
                isActive: account.active,
                showsCachedUsage: account.showsCachedUsage,
                showsActive: account.usage?.isLegacyGemini != true,
                canRemove: account.saved && account.email != nil,
                actionsDisabled: store.busyMessage != nil,
                lastSuccess: nil,
                orcaSelected: orcaSelected,
                showsOrcaMismatch: orcaSelected && !account.active,
                chatAuth: orcaSelected ? store.orcaChatAuth : nil,
                canSyncOrca: orcaAccount != nil
                    && (account.saved || account.active),
                onSyncOrca: {
                    if let email = account.email, let orcaAccount {
                        store.switchOrcaAccount(to: email, expectedID: orcaAccount.id)
                    }
                },
                onRemove: {
                    if let email = account.email { store.removeAntigravityAccount(email) }
                }
            )
        case .gemini:
            GeminiCard(
                usage: nil,
                expanded: nil,
                error: store.geminiError,
                email: nil,
                isActive: false,
                showsCachedUsage: false,
                showsActive: false,
                canRemove: false,
                actionsDisabled: true,
                lastSuccess: store.geminiLastSuccess,
                orcaSelected: false,
                showsOrcaMismatch: false,
                chatAuth: store.orcaChatAuth,
                canSyncOrca: false,
                onSyncOrca: {},
                onRemove: {}
            )
        }
    }

    /// The active account starts expanded, the others collapsed; a click flips
    /// it in the store so rebuilding the popover keeps the choice.
    private func binding(for account: Account) -> Binding<Bool> {
        Binding(
            get: { store.isAccountExpanded(account) },
            set: { store.setAccountExpanded(account, $0) }
        )
    }

    private func binding(for account: AntigravityAccount) -> Binding<Bool> {
        Binding(
            get: { store.isAntigravityExpanded(account) },
            set: { store.setAntigravityExpanded(account, $0) }
        )
    }
}

// MARK: - Messages

struct StatusMessages: View {
    @EnvironmentObject private var store: UsageStore

    var body: some View {
        if let message = store.errorMessage {
            Label {
                Text(verbatim: message).fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "exclamationmark.triangle.fill")
            }
            .font(.system(size: 11))
            .foregroundStyle(UsageLevel.critical.color)
        }
        if let notice = store.noticeMessage {
            Label {
                Text(verbatim: notice).fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "checkmark.circle.fill")
            }
            .font(.system(size: 11))
            .foregroundStyle(Theme.success)
        }
        if let busy = store.busyMessage {
            HStack(spacing: 6) {
                ProgressView().controlSize(.small)
                Text(verbatim: busy).font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
    }
}

// MARK: - Account card

struct AccountCard: View {
    let account: Account
    @Binding var expanded: Bool
    let actionsDisabled: Bool
    let onSwitch: () -> Void
    let onRenew: () -> Void
    let onRemove: () -> Void

    @State private var confirmingRemove = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "line.3.horizontal")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(.tertiary)
                    .help("Drag to reorder")
                ProviderIconView(provider: .claude, size: 13)
                Text(verbatim: account.displayName)
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if account.active {
                    Pill(text: "ACTIVE", color: Theme.activeAccent)
                }
                if let kind = account.kindLabel {
                    Pill(text: kind, color: .secondary)
                }
                if account.isDisabled {
                    Pill(text: "DISABLED", color: .secondary)
                }
                Spacer(minLength: 4)
                if !expanded, let pct = account.tightestPct {
                    Text(verbatim: "\(Int(pct.rounded()))%")
                        .font(.system(size: 12, weight: .bold).monospacedDigit())
                        .foregroundStyle(UsageLevel(pct).color)
                }
                Image(systemName: "chevron.down")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .rotationEffect(.degrees(expanded ? 180 : 0))
            }
            .contentShape(Rectangle())
            .onTapGesture {
                withAnimation(.easeInOut(duration: 0.2)) { expanded.toggle() }
            }

            if expanded {
                details
                    .transition(.opacity.combined(with: .move(edge: .top)))
            } else if let usage = account.shownUsage {
                CompactBars(usage: usage)
            }
        }
        .card(highlighted: account.active)
    }

    @ViewBuilder
    private var details: some View {
        if let usage = account.shownUsage {
            if let w = usage.fiveHour {
                UsageBar(label: "5h", pct: w.pct, reset: w.resetDate)
            }
            if let w = usage.sevenDay {
                UsageBar(label: "7d", pct: w.pct, reset: w.resetDate)
            }
            ForEach(usage.scoped ?? [], id: \.self) { w in
                UsageBar(label: w.name ?? "model", pct: w.pct, reset: w.resetDate)
            }
        }
        if !account.statusText.isEmpty {
            Text(verbatim: account.statusText)
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        if confirmingRemove {
            removeConfirmation
        } else {
            HStack(spacing: 8) {
                if account.isStale {
                    Text(verbatim: "Last known reading")
                        .font(.system(size: 10))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button {
                    confirmingRemove = true
                } label: {
                    Image(systemName: "trash")
                }
                .controlSize(.small)
                .help("Remove this account from Claude Swap")
                .disabled(actionsDisabled)
                Button(action: onRenew) {
                    Image(systemName: "person.badge.key")
                }
                .controlSize(.small)
                .help("Sign in again (for example when this account's login expired)")
                .disabled(actionsDisabled)
                if !account.active {
                    Button("Switch", action: onSwitch)
                        .controlSize(.small)
                        .buttonStyle(.borderedProminent)
                        .disabled(actionsDisabled)
                }
            }
        }
    }

    private var removeConfirmation: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(verbatim: "Remove \(account.displayName) from Claude Swap?")
                .font(.system(size: 12, weight: .semibold))
                .fixedSize(horizontal: false, vertical: true)
            Text(verbatim: account.active
                 ? "Only the copy saved in Claude Swap is removed. Claude Code stays signed in to this account, but Claude Swap no longer lists it."
                 : "Only the copy saved in Claude Swap is removed. Claude Code and the account itself are not changed.")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Cancel") { confirmingRemove = false }
                    .controlSize(.small)
                Button("Remove") {
                    confirmingRemove = false
                    onRemove()
                }
                .controlSize(.small)
                .buttonStyle(.borderedProminent)
                .tint(UsageLevel.critical.color)
            }
        }
        .padding(8)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(UsageLevel.critical.color.opacity(0.08))
        )
    }
}

/// Two thin bars (5h, 7d) for a collapsed card.
struct CompactBars: View {
    let usage: AccountUsage

    var body: some View {
        HStack(spacing: 8) {
            if let w = usage.fiveHour { MiniBar(label: "5h", pct: w.pct) }
            if let w = usage.sevenDay { MiniBar(label: "7d", pct: w.pct) }
        }
    }
}

struct MiniBar: View {
    let label: String
    let pct: Double

    var body: some View {
        HStack(spacing: 5) {
            Text(verbatim: label)
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(.secondary)
            BarTrack(pct: pct, height: 5)
        }
    }
}

struct Pill: View {
    let text: String
    let color: Color

    var body: some View {
        Text(verbatim: text)
            .font(.system(size: 8.5, weight: .heavy))
            .foregroundStyle(color)
            .padding(.horizontal, 5)
            .padding(.vertical, 2)
            .background(Capsule().fill(color.opacity(0.15)))
    }
}

// MARK: - Usage bar

/// A rounded bar drawn by hand: the system ProgressView ignores custom
/// colours on macOS, which made every bar the same grey.
struct BarTrack: View {
    let pct: Double
    var height: CGFloat = 8

    var body: some View {
        let fraction = CGFloat(min(max(pct, 0), 100) / 100)
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(Theme.track)
                Capsule()
                    .fill(UsageLevel(pct).color)
                    .frame(width: fraction > 0 ? max(geo.size.width * fraction, height) : 0)
            }
        }
        .frame(height: height)
    }
}

/// Absolute reset times in one fixed-width shape ("11/09 (Mon) 14:32").
enum ResetFormat {
    private static let formatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "MM/dd (EEE) HH:mm"
        return f
    }()

    static func absolute(_ date: Date) -> String {
        formatter.string(from: date)
    }
}

struct UsageBar: View {
    let label: String
    let pct: Double
    let reset: Date?
    var labelWidth: CGFloat = 52

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 8) {
                Text(verbatim: label)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .frame(width: labelWidth, alignment: .leading)
                BarTrack(pct: pct)
                Text(verbatim: "\(Int(pct.rounded()))%")
                    .font(.system(size: 12, weight: .bold).monospacedDigit())
                    .foregroundStyle(UsageLevel(pct).color)
                    .frame(width: 42, alignment: .trailing)
            }
            if let reset, reset > Date() {
                // The absolute time is pinned to the right edge, so it stays
                // in place however long the relative countdown is.
                HStack(spacing: 8) {
                    (Text("Resets in ") + Text(reset, style: .relative))
                        .lineLimit(1)
                    Spacer(minLength: 8)
                    Text(verbatim: ResetFormat.absolute(reset))
                        .monospacedDigit()
                        .lineLimit(1)
                }
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
                .padding(.leading, labelWidth + 8)
            }
        }
    }
}

// MARK: - ChatGPT

struct ChatGPTCard: View {
    let usage: ChatGPTUsage?
    @Binding var expanded: Bool
    let error: String?
    let lastSuccess: Date?

    /// Loading and error text has nothing to fold, so it always shows.
    private var isExpanded: Bool { expanded || usage == nil }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "line.3.horizontal")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(.tertiary)
                    .help("Drag to reorder")
                ProviderIconView(provider: .chatgpt, size: 14)
                Text(verbatim: "ChatGPT")
                    .font(.system(size: 13, weight: .semibold))
                if let plan = usage?.plan {
                    Pill(text: plan.uppercased(), color: Theme.activeAccent)
                }
                Spacer()
                if let email = usage?.email {
                    Text(verbatim: email)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                if !isExpanded,
                   let pct = usage?.limits.flatMap(\.windows).map(\.usedPercent).max() {
                    Text(verbatim: "\(Int(pct.rounded()))%")
                        .font(.system(size: 12, weight: .bold).monospacedDigit())
                        .foregroundStyle(UsageLevel(pct).color)
                }
                if usage != nil {
                    Image(systemName: "chevron.down")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .rotationEffect(.degrees(isExpanded ? 180 : 0))
                }
            }
            .contentShape(Rectangle())
            .onTapGesture {
                guard usage != nil else { return }
                withAnimation(.easeInOut(duration: 0.2)) { expanded.toggle() }
            }
            if isExpanded {
                details
                    .transition(.opacity.combined(with: .move(edge: .top)))
            } else if let limit = usage?.limits.first {
                HStack(spacing: 8) {
                    ForEach(limit.windows) { MiniBar(label: $0.label, pct: $0.usedPercent) }
                }
            }
        }
        .card()
    }

    @ViewBuilder
    private var details: some View {
        if let usage {
            if usage.limits.isEmpty {
                Text(verbatim: "No rate limits reported for this plan.")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
            ForEach(usage.limits) { limit in
                if usage.limits.count > 1 {
                    Text(verbatim: limit.name)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.secondary)
                }
                ForEach(limit.windows) { w in
                    UsageBar(label: w.label, pct: w.usedPercent, reset: w.resetDate)
                }
                if limit.limitReached == true {
                    Text(verbatim: "Limit reached")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(UsageLevel.critical.color)
                }
            }
            if let credits = usage.credits {
                if credits.unlimited == true {
                    Text(verbatim: "Credits: unlimited").font(.system(size: 10)).foregroundStyle(.secondary)
                } else if let balance = credits.balance, !balance.isEmpty {
                    Text(verbatim: "Credits: \(balance)").font(.system(size: 10)).foregroundStyle(.secondary)
                }
            }
        } else if let error {
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: error)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let lastSuccess {
                    (Text("Last successful update ")
                        + Text(lastSuccess, style: .relative) + Text(" ago"))
                        .font(.system(size: 10))
                        .foregroundStyle(.secondary)
                }
            }
        } else {
            Text(verbatim: "Loading…")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
        }
    }
}

// MARK: - Antigravity / Gemini

struct GeminiCard: View {
    let usage: GeminiUsage?
    /// nil for the placeholder card, which has nothing to fold.
    let expanded: Binding<Bool>?
    let error: String?
    let email: String?
    let isActive: Bool
    let showsCachedUsage: Bool
    let showsActive: Bool
    let canRemove: Bool
    let actionsDisabled: Bool
    let lastSuccess: Date?
    let orcaSelected: Bool
    let showsOrcaMismatch: Bool
    let chatAuth: OrcaAccounts.Snapshot.ChatAuth?
    let canSyncOrca: Bool
    let onSyncOrca: () -> Void
    let onRemove: () -> Void

    @EnvironmentObject private var store: UsageStore
    @State private var confirmingRemove = false

    private var displayEmail: String? { email ?? usage?.email }
    private var isExpanded: Bool { expanded?.wrappedValue ?? true }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "line.3.horizontal")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(.tertiary)
                    .help("Drag to reorder")
                ProviderIconView(provider: .gemini, size: 14)
                Text(verbatim: usage?.displayTitle ?? "Antigravity")
                    .font(.system(size: 13, weight: .semibold))
                if showsActive && isActive {
                    Pill(text: "ACTIVE", color: Theme.activeAccent)
                        .help("Current agy login")
                }
                if orcaSelected {
                    Pill(text: "ORCA", color: Theme.success)
                }
                if let plan = usage?.plan {
                    Pill(text: plan.uppercased(), color: .secondary)
                }
                Spacer(minLength: 4)
                if !isExpanded, let pct = usage?.tightestPct {
                    Text(verbatim: "\(Int(pct.rounded()))%")
                        .font(.system(size: 12, weight: .bold).monospacedDigit())
                        .foregroundStyle(UsageLevel(pct).color)
                }
                if expanded != nil {
                    Image(systemName: "chevron.down")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .rotationEffect(.degrees(isExpanded ? 180 : 0))
                }
            }
            .contentShape(Rectangle())
            .onTapGesture {
                withAnimation(.easeInOut(duration: 0.2)) { expanded?.wrappedValue.toggle() }
            }
            if let email = displayEmail {
                Text(verbatim: email)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            if isExpanded {
                details
                    .transition(.opacity.combined(with: .move(edge: .top)))
            } else if let group = usage?.primaryBucketGroup {
                HStack(spacing: 8) {
                    ForEach(group.buckets) { MiniBar(label: $0.label, pct: $0.usedPercent) }
                }
            }
        }
        .card(highlighted: showsActive && isActive)
    }

    @ViewBuilder
    private var details: some View {
        if showsOrcaMismatch {
            note("Orca selected this account, but agy did not report it as active.")
        }
        if let chatAuth, let text = chatAuthNote(chatAuth) {
            note(text)
        }
        if let usage {
            if usage.buckets.isEmpty {
                Text(verbatim: "No quota buckets reported for this account.")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            } else if !usage.bucketGroups.isEmpty {
                ForEach(usage.bucketGroups) { group in
                    if usage.bucketGroups.count > 1 {
                        groupHeader(group)
                    }
                    if usage.bucketGroups.count <= 1
                        || !store.isAntigravityGroupCollapsed(group.name) {
                        ForEach(group.buckets) { bucket in
                            UsageBar(
                                label: bucket.label,
                                pct: bucket.usedPercent,
                                reset: bucket.resetDate
                            )
                        }
                    }
                }
            } else {
                ForEach(usage.buckets) { bucket in
                    UsageBar(
                        label: bucket.label,
                        pct: bucket.usedPercent,
                        reset: bucket.resetDate,
                        labelWidth: 68
                    )
                }
            }
            if showsCachedUsage {
                if let fetched = usage.fetchedDate {
                    (Text("Cached usage, last checked ")
                        + Text(fetched, style: .relative) + Text(" ago"))
                        .font(.system(size: 10))
                        .foregroundStyle(.secondary)
                } else {
                    note("Cached usage from the last active check.")
                }
            }
        }
        if let error {
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: error)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let lastSuccess {
                    (Text("Last successful update ")
                        + Text(lastSuccess, style: .relative) + Text(" ago"))
                        .font(.system(size: 10))
                        .foregroundStyle(.secondary)
                }
            }
        } else if usage == nil {
            Text(verbatim: "Loading…")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
        }
        if confirmingRemove {
            removeConfirmation
        } else if canRemove || canSyncOrca {
            HStack(spacing: 8) {
                Spacer()
                if canRemove {
                    Button {
                        confirmingRemove = true
                    } label: {
                        Image(systemName: "trash")
                    }
                    .controlSize(.small)
                    .help("Remove this Antigravity account from Claude Swap")
                }
                if canSyncOrca {
                    if isActive {
                        Button(action: onSyncOrca) {
                            Image(systemName: "arrow.triangle.2.circlepath")
                        }
                        .controlSize(.small)
                        .accessibilityLabel("Sync Orca with the active agy account")
                        .help("Sync Orca with the active agy account")
                    } else {
                        Button("Switch", action: onSyncOrca)
                            .controlSize(.small)
                            .buttonStyle(.borderedProminent)
                            .help("Switch Orca and the shared agy login. Existing chats may keep their previous login.")
                    }
                }
            }
            .disabled(actionsDisabled)
        }
    }

    private func note(_ text: String) -> some View {
        Text(verbatim: text)
            .font(.system(size: 10))
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    private func chatAuthNote(_ state: OrcaAccounts.Snapshot.ChatAuth) -> String? {
        switch state {
        case .agySignedOut:
            return "Orca reports chat as signed out. The agy login is checked separately."
        case .unconfirmed:
            return "Orca has not confirmed the selected account for chat."
        case .usesAgy, .unknown:
            return nil
        }
    }

    private func groupHeader(_ group: GeminiBucketGroup) -> some View {
        let collapsed = store.isAntigravityGroupCollapsed(group.name)
        let tightest = group.buckets.map(\.usedPercent).max() ?? 0
        let summary = group.buckets
            .map { "\($0.label) \(Int($0.usedPercent.rounded()))%" }
            .joined(separator: " · ")
        return Button {
            withAnimation(.easeInOut(duration: 0.2)) {
                store.toggleAntigravityGroup(group.name)
            }
        } label: {
            HStack(spacing: 4) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 9, weight: .semibold))
                    .rotationEffect(.degrees(collapsed ? 0 : 90))
                Text(verbatim: group.name)
                    .font(.system(size: 11, weight: .medium))
                Spacer(minLength: 4)
                if collapsed {
                    Text(verbatim: summary)
                        .font(.system(size: 10, weight: .semibold).monospacedDigit())
                        .foregroundStyle(UsageLevel(tightest).color)
                }
            }
            .foregroundStyle(.secondary)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(collapsed ? "Show this group" : "Hide this group")
    }

    private var removeConfirmation: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(verbatim: "Remove \(displayEmail ?? "") from Claude Swap?")
                .font(.system(size: 12, weight: .semibold))
                .fixedSize(horizontal: false, vertical: true)
            Text(verbatim: isActive
                 ? "Only the copy saved in Claude Swap is removed. Antigravity stays signed in to this account, so it can still appear as the current login."
                 : "Only the copy saved in Claude Swap is removed. Antigravity and the account itself are not changed.")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Cancel") { confirmingRemove = false }
                    .controlSize(.small)
                Button("Remove") {
                    confirmingRemove = false
                    onRemove()
                }
                .controlSize(.small)
                .buttonStyle(.borderedProminent)
                .tint(UsageLevel.critical.color)
            }
        }
        .padding(8)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(UsageLevel.critical.color.opacity(0.08))
        )
    }
}

// MARK: - Add / sign in again

/// Says, at the top of the sign-in screen, which account is affected.
struct TargetBanner: View {
    let target: AccountTarget

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: isNew ? "person.crop.circle.badge.plus" : "arrow.triangle.2.circlepath")
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(Theme.activeAccent)
                .frame(width: 28, height: 28)
                .background(Circle().fill(Theme.activeAccent.opacity(0.14)))
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: isNew ? "This adds a new account" : "This signs in again")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                Text(verbatim: name)
                    .font(.system(size: 13, weight: .semibold))
                    .lineLimit(1)
                    .truncationMode(.middle)
                if let detail {
                    Text(verbatim: detail)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
            }
            Spacer(minLength: 0)
        }
        .card()
    }

    private var isNew: Bool { target == .new }

    private var name: String {
        switch target {
        case .new: return "Whichever account you sign in with"
        case .renew(_, _, let name, _): return name
        }
    }

    private var detail: String? {
        switch target {
        case .new: return "Its email is read from the login."
        case .renew(_, let email, let name, _): return email == name ? nil : email
        }
    }
}

/// One screen for adding an account or signing one in again: Terminal runs
/// `claude auth login`, then the login is imported. Only full logins can
/// show usage, so tokens and API keys are not offered here (they remain
/// available from the command line: `cswap setup-token`).
struct AccountPanel: View {
    @EnvironmentObject private var store: UsageStore
    let target: AccountTarget
    let finished: () -> Void

    private var isNew: Bool { target == .new }

    private var renewEmail: String? {
        if case .renew(_, let email, _, _) = target, !email.hasSuffix("@token.local") {
            return email
        }
        return nil
    }

    private var renewKind: String? {
        if case .renew(_, _, _, let kind) = target { return kind }
        return nil
    }

    private var renewName: String {
        if case .renew(_, _, let name, _) = target { return name }
        return ""
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            TargetBanner(target: target)
            StatusMessages()

            if renewKind == "setup_token" || renewKind == "api_key" {
                Note(text: "This is a token account, so its usage can't be shown. Signing in creates a full login for it (usage included); afterwards remove the token entry with its trash button.")
            }

            VStack(alignment: .leading, spacing: 8) {
                SectionTitle(text: "What happens")
                Step(number: 1, text: "A Terminal window opens and runs claude auth login.")
                Step(number: 2, text: isNew
                     ? "Your browser opens. Sign in with the Claude account you want to add."
                     : "Your browser opens. Sign in as \(renewEmail ?? renewName).")
                Step(number: 3, text: isNew
                     ? "The account is added automatically and appears in the list."
                     : "The account's saved sign-in is updated automatically.")
                Text(verbatim: "Claude Code stays signed in to that account afterwards; switch back to any other account from the list.")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 2)
            }
            .card()

            HStack {
                Spacer()
                Button {
                    store.signInInTerminal(email: renewEmail)
                } label: {
                    Label("Sign in with Terminal", systemImage: "terminal")
                        .padding(.horizontal, 4)
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
            }

            Divider()

            VStack(alignment: .leading, spacing: 6) {
                Text(verbatim: isNew
                     ? "Already signed in to it in Claude Code?"
                     : "Already signed in as this account in Claude Code?")
                    .font(.system(size: 12, weight: .semibold))
                HStack(alignment: .firstTextBaseline) {
                    Text(verbatim: "Import that login without opening Terminal.")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("Import current login") {
                        store.addCurrentLogin { ok in if ok { finished() } }
                    }
                    .controlSize(.small)
                    .disabled(store.busyMessage != nil)
                }
            }

            if isNew {
                Divider()

                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 6) {
                        ProviderIconView(provider: .gemini, size: 13)
                        Text(verbatim: "Add an Antigravity account")
                            .font(.system(size: 12, weight: .semibold))
                    }
                    HStack(alignment: .firstTextBaseline) {
                        Text(verbatim: "Terminal runs agy login. Antigravity stays signed in to its current account afterwards.")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer()
                        Button("Sign in with agy") { store.signInAntigravityInTerminal() }
                            .controlSize(.small)
                    }
                }
            }
        }
    }
}

struct Step: View {
    let number: Int
    let text: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(verbatim: "\(number)")
                .font(.system(size: 10, weight: .bold))
                .foregroundStyle(.white)
                .frame(width: 16, height: 16)
                .background(Circle().fill(Theme.activeAccent))
            Text(verbatim: text)
                .font(.system(size: 12))
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct Note: View {
    let text: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Image(systemName: "info.circle")
                .font(.system(size: 11))
            Text(verbatim: text)
                .font(.system(size: 11))
                .fixedSize(horizontal: false, vertical: true)
        }
        .foregroundStyle(.secondary)
        .padding(.horizontal, 2)
    }
}

struct SectionTitle: View {
    let text: String

    var body: some View {
        Text(verbatim: text)
            .font(.system(size: 12, weight: .semibold))
            .foregroundStyle(.primary)
    }
}

// MARK: - Settings

struct SettingsPanel: View {
    @EnvironmentObject private var store: UsageStore
    /// Source key of the menu bar row being dragged, while a drag is in progress.
    @State private var draggingSource: String?
    let done: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            StatusMessages()
            VStack(alignment: .leading, spacing: 8) {
                Toggle(isOn: $store.showChatGPT) {
                    HStack(spacing: 6) {
                        ProviderIconView(provider: .chatgpt, size: 13)
                        Text(verbatim: "Show ChatGPT (Codex) usage")
                    }
                }
                Toggle(isOn: $store.showGemini) {
                    HStack(spacing: 6) {
                        ProviderIconView(provider: .gemini, size: 13)
                        Text(verbatim: "Show Antigravity (Gemini) usage")
                    }
                }
                Toggle("Launch at login", isOn: Binding(
                    get: { store.launchAtLogin },
                    set: { store.setLaunchAtLogin($0) }
                ))
            }
            .card()
            menuBarDisplayCard
            VStack(alignment: .leading, spacing: 6) {
                SectionTitle(text: "claude-swap")
                Text(verbatim: "Using: \(store.cswapDescription.isEmpty ? "…" : store.cswapDescription)")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Text(verbatim: "Use a different cswap (empty = the one bundled in this app):")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                TextField("~/.local/bin/cswap", text: $store.cswapPath)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 12, design: .monospaced))
            }
            .card()
            HStack {
                Spacer()
                Button("Done") {
                    done()
                    store.refresh(forceChatGPT: true, forceGemini: true)
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .onAppear {
            store.describeCswap()
            draggingSource = nil
        }
    }

    private func sourceBinding(_ key: String) -> Binding<Bool> {
        Binding(
            get: { store.isMenuBarSourceEnabled(key) },
            set: { store.setMenuBarSource(key, enabled: $0) }
        )
    }

    /// With one Claude account the row is a single switch for both Claude keys.
    private func sourceToggleBinding(for item: UsageStore.MenuBarItem) -> Binding<Bool> {
        guard item.provider == .claude,
              store.orderedAccounts.count == 1,
              let only = store.orderedAccounts.first else {
            return sourceBinding(item.key)
        }
        return Binding(
            get: {
                store.isMenuBarSourceEnabled(UsageStore.claudeActiveSource)
                    || store.isMenuBarSourceEnabled(UsageStore.claudeAccountSource(only))
            },
            set: { enabled in
                store.setMenuBarSource(UsageStore.claudeActiveSource, enabled: enabled)
                if !enabled {
                    store.setMenuBarSource(UsageStore.claudeAccountSource(only), enabled: false)
                }
            }
        )
    }

    private var menuBarDisplayCard: some View {
        VStack(alignment: .leading, spacing: 7) {
            SectionTitle(text: "Menu bar display")
            Text(verbatim: "Choose which usage appears in the menu bar. Drag the enabled rows to set their left-to-right order.")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            ForEach(store.menuBarSettingsItems) { item in
                menuBarRow(item)
            }

            Text(verbatim: "Space between items (points)")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .padding(.top, 4)
            Picker("Space between items", selection: $store.menuBarSpacing) {
                ForEach(UsageStore.menuBarSpacingOptions, id: \.self) { points in
                    Text(verbatim: "\(points)").tag(points)
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
        }
        .onDrop(of: [UTType.text], isTargeted: nil) { _ in
            // A drop between or below the rows still ends the drag.
            draggingSource = nil
            return true
        }
        .font(.system(size: 12))
        .card()
    }

    private func menuBarRow(_ item: UsageStore.MenuBarItem) -> some View {
        let enabled = store.isMenuBarSourceEnabled(item.key)
        let content = HStack(spacing: 6) {
            // Hidden rather than removed on disabled rows, so checkboxes line up.
            Image(systemName: "line.3.horizontal")
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.tertiary)
                .help("Drag to reorder")
                .opacity(enabled ? 1 : 0)
            Toggle(isOn: sourceToggleBinding(for: item)) {
                HStack(spacing: 6) {
                    ProviderIconView(provider: item.provider, size: 13)
                    Text(verbatim: item.title)
                }
            }
            Spacer(minLength: 4)
            if enabled && !item.windowNames.isEmpty {
                windowToggles(for: item)
            }
        }
        return Group {
            if enabled {
                content.onDrag {
                    draggingSource = item.key
                    return NSItemProvider(object: item.key as NSString)
                }
            } else {
                content
            }
        }
        .opacity(draggingSource == item.key ? 0.45 : 1)
        .onDrop(
            of: [UTType.text],
            delegate: CardDropDelegate(
                target: item.key,
                dragging: $draggingSource,
                move: { store.moveMenuBarSource($0, to: $1) }
            )
        )
    }

    private func windowToggles(for item: UsageStore.MenuBarItem) -> some View {
        let visibleCount = item.windowNames.filter {
            store.isWindowVisible(item.key, $0)
        }.count
        return HStack(spacing: 6) {
            ForEach(Array(item.windowNames.enumerated()), id: \.offset) { _, name in
                Toggle(name, isOn: Binding(
                    get: { store.isWindowVisible(item.key, name) },
                    set: { store.setWindowVisible(item.key, name, visible: $0) }
                ))
                .toggleStyle(.checkbox)
                .controlSize(.mini)
                .font(.system(size: 10))
                // The last visible window can't be turned off.
                .disabled(store.isWindowVisible(item.key, name) && visibleCount <= 1)
            }
        }
    }
}

// MARK: - Layout helpers

/// A scroll view exactly as tall as its content, up to `maxHeight`.
struct FittingScrollView<Content: View>: View {
    let maxHeight: CGFloat
    let content: Content
    @State private var contentHeight: CGFloat = 0

    init(maxHeight: CGFloat, @ViewBuilder content: () -> Content) {
        self.maxHeight = maxHeight
        self.content = content()
    }

    var body: some View {
        ScrollView(.vertical, showsIndicators: contentHeight > maxHeight) {
            content
                .background(
                    GeometryReader { geo in
                        Color.clear.preference(key: ContentHeightKey.self, value: geo.size.height)
                    }
                )
        }
        .frame(height: min(max(contentHeight, 1), maxHeight))
        .onPreferenceChange(ContentHeightKey.self) { contentHeight = $0 }
    }
}

private struct ContentHeightKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

/// Live reordering while a card is dragged over another one.
struct CardDropDelegate: DropDelegate {
    let target: String
    @Binding var dragging: String?
    let move: (String, String) -> Void

    func dropEntered(info: DropInfo) {
        guard let dragging, dragging != target else { return }
        withAnimation(.easeInOut(duration: 0.15)) { move(dragging, target) }
    }

    func dropUpdated(info: DropInfo) -> DropProposal? {
        DropProposal(operation: .move)
    }

    func performDrop(info: DropInfo) -> Bool {
        dragging = nil
        return true
    }
}
