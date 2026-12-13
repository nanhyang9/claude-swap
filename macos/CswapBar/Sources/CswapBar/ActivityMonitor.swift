// 화면 잠금·절전·세션 알림을 차단 사유로 변환해 자동 조회 중지와 복귀를 조정하는 감시자

import AppKit
import Foundation

/// One activity signal the app reacts to. AppKit notification names and the
/// screen-lock adapter are translated into these; tests inject them directly.
enum ActivitySignal: Equatable {
    case screensSlept
    case screensWoke
    case systemWillSleep
    case systemDidWake
    case sessionResignedActive
    case sessionBecameActive
    case screenLocked
    case screenUnlocked
}

/// Bridges system activity to `PollScheduler` block reasons.
///
/// Screen sleep and screen lock are separate reasons: waking the display does
/// not mean the login session is unlocked, so polls stay suspended until the
/// separate unlock signal clears the lock reason.
///
/// `com.apple.screenIsLocked` / `com.apple.screenIsUnlocked` are private
/// distributed notifications. They are best-effort: if a future macOS stops
/// posting them, display sleep/wake and session activation still suspend and
/// resume polling, but a lock with the display on may go unnoticed.
final class ActivityMonitor {
    private let onBlock: (PollBlockReason) -> Void
    private let onUnblock: (PollBlockReason) -> Void

    private var workspaceObservers: [NSObjectProtocol] = []
    private var distributedObservers: [NSObjectProtocol] = []
    private(set) var isWatching = false

    var observerCount: Int {
        workspaceObservers.count + distributedObservers.count
    }

    init(
        onBlock: @escaping (PollBlockReason) -> Void,
        onUnblock: @escaping (PollBlockReason) -> Void
    ) {
        self.onBlock = onBlock
        self.onUnblock = onUnblock
    }

    /// Registers once; repeated calls do not duplicate observers.
    func start() {
        guard !isWatching else { return }
        isWatching = true

        let workspace = NSWorkspace.shared.notificationCenter
        observe(workspace, NSWorkspace.screensDidSleepNotification, .screensSlept)
        observe(workspace, NSWorkspace.screensDidWakeNotification, .screensWoke)
        observe(workspace, NSWorkspace.willSleepNotification, .systemWillSleep)
        observe(workspace, NSWorkspace.didWakeNotification, .systemDidWake)
        observe(workspace, NSWorkspace.sessionDidResignActiveNotification, .sessionResignedActive)
        observe(workspace, NSWorkspace.sessionDidBecomeActiveNotification, .sessionBecameActive)

        let distributed = DistributedNotificationCenter.default()
        observeDistributed(distributed, "com.apple.screenIsLocked", .screenLocked)
        observeDistributed(distributed, "com.apple.screenIsUnlocked", .screenUnlocked)
    }

    /// Removes every observer. Safe to call more than once.
    func stop() {
        guard isWatching else { return }
        isWatching = false

        let workspace = NSWorkspace.shared.notificationCenter
        workspaceObservers.forEach { workspace.removeObserver($0) }
        workspaceObservers.removeAll()

        let distributed = DistributedNotificationCenter.default()
        distributedObservers.forEach { distributed.removeObserver($0) }
        distributedObservers.removeAll()
    }

    /// Applies one signal. Duplicate blocks and releases are harmless: the
    /// scheduler keeps a set of reasons and only the last release refreshes.
    func handle(_ signal: ActivitySignal) {
        switch signal {
        case .screensSlept: onBlock(.screenAsleep)
        case .screensWoke: onUnblock(.screenAsleep)
        case .systemWillSleep: onBlock(.systemAsleep)
        case .systemDidWake: onUnblock(.systemAsleep)
        case .sessionResignedActive: onBlock(.sessionInactive)
        case .sessionBecameActive: onUnblock(.sessionInactive)
        case .screenLocked: onBlock(.screenLocked)
        case .screenUnlocked: onUnblock(.screenLocked)
        }
    }

    private func observe(
        _ center: NotificationCenter,
        _ name: Notification.Name,
        _ signal: ActivitySignal
    ) {
        let token = center.addObserver(
            forName: name, object: nil, queue: .main
        ) { [weak self] _ in
            self?.handle(signal)
        }
        workspaceObservers.append(token)
    }

    private func observeDistributed(
        _ center: DistributedNotificationCenter,
        _ name: String,
        _ signal: ActivitySignal
    ) {
        // The block form inherits NotificationCenter's default coalescing
        // suspension behavior; the app is never suspended while polling, so
        // the lock/unlock pair still arrives in order.
        let token = center.addObserver(
            forName: Notification.Name(name),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.handle(signal)
        }
        distributedObservers.append(token)
    }

    deinit {
        stop()
    }
}
