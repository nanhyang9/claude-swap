// 서비스별 조회 기한을 단발 타이머로 관리하고 요청 병합과 세대를 검사하는 스케줄러

import Foundation

/// The three polled services. The raw values match cswap's provider names.
enum Provider: String, CaseIterable, Codable, Hashable {
    case claude
    case chatgpt
    case antigravity
}

/// Reasons that may suspend automatic polling (wired by the lock/sleep work).
/// While any reason remains, automatic fetches are cancelled and deferred.
enum PollBlockReason: String, CaseIterable, Hashable {
    case screenLocked
    /// The display sleeps independently of the login lock.
    case screenAsleep
    case systemAsleep
    case sessionInactive
}

/// Per-service cadence. Defaults are spec values; tests override them.
struct PollTiming: Equatable {
    var claudeNormal: TimeInterval = 180
    var claudeUrgent: TimeInterval = 60
    /// Legacy cswap without schedule metadata: the old 60-second check.
    var claudeLegacy: TimeInterval = 60
    var chatgpt: TimeInterval = 300
    var antigravity: TimeInterval = 600
    var toleranceFraction: TimeInterval = 0.10
    var toleranceCap: TimeInterval = 15

    /// Timer tolerance: 10% of the remaining time, capped at 15 seconds.
    func tolerance(remaining: TimeInterval) -> TimeInterval {
        min(max(0, remaining) * toleranceFraction, toleranceCap)
    }
}

/// What one provider's finished fetch means to the scheduler.
struct PollResult: Equatable {
    let succeeded: Bool
    let schedule: ClaudeSchedule?

    init(succeeded: Bool, schedule: ClaudeSchedule? = nil) {
        self.succeeded = succeeded
        self.schedule = schedule
    }
}

/// One fetch unit. Automatic fetches group every provider due at the same
/// instant; the batch carries the generation each provider had when it began.
struct PollBatch: Equatable {
    let id: Int
    let providers: [Provider]
    let generations: [Provider: Int]
}

/// One-shot timer seam so tests can fire without a run loop.
protocol PollTimerScheduling: AnyObject {
    func schedule(at date: Date, tolerance: TimeInterval, fire: @escaping () -> Void)
    func cancel()
}

/// Production timer on the main run loop. It never fires before `date`.
final class RunLoopPollTimer: PollTimerScheduling {
    private var timer: Timer?

    func schedule(at date: Date, tolerance: TimeInterval, fire: @escaping () -> Void) {
        cancel()
        let interval = max(0, date.timeIntervalSinceNow)
        let timer = Timer(timeInterval: interval, repeats: false) { _ in fire() }
        timer.tolerance = max(0, tolerance)
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    func cancel() {
        timer?.invalidate()
        timer = nil
    }
}

/// Single source of truth for every automatic refresh deadline.
///
/// All state is expected to be touched on the main thread. The scheduler does
/// not know how to run cswap: `onFetch` hands a batch to the caller, which must
/// eventually call `complete(batch:results:at:)`.
final class PollScheduler {
    private let timing: PollTiming
    private let clock: () -> Date
    private let timer: PollTimerScheduling

    /// Called on the main thread when a batch should run.
    var onFetch: ((PollBatch) -> Void)?

    private(set) var enabled: Set<Provider>
    private(set) var deadlines: [Provider: Date] = [:]
    private(set) var lastSuccess: [Provider: Date] = [:]
    private(set) var claudeSchedule: ClaudeSchedule?
    private(set) var inFlight: PollBatch?
    private(set) var blockedReasons: Set<PollBlockReason> = []

    private var pendingForced: Set<Provider> = []
    private var generations: [Provider: Int] = [:]
    private var changesInFlight = 0
    private var nextBatchID = 1
    private var supportsClaudeSchedule = false
    private var stopped = false

    init(
        enabled: Set<Provider> = Set(Provider.allCases),
        timing: PollTiming = PollTiming(),
        clock: @escaping () -> Date = { Date() },
        timer: PollTimerScheduling = RunLoopPollTimer()
    ) {
        self.enabled = enabled
        self.timing = timing
        self.clock = clock
        self.timer = timer
        for provider in Provider.allCases {
            generations[provider] = 0
        }
    }

    var isFetching: Bool { inFlight != nil }
    var isBlocked: Bool { !blockedReasons.isEmpty }

    /// True when the provider has no deadline yet or its deadline has passed.
    func isDue(_ provider: Provider, at date: Date) -> Bool {
        guard enabled.contains(provider) else { return false }
        guard let deadline = deadlines[provider] else { return true }
        return date >= deadline
    }

    /// Providers already due at `date`, ignoring the timer tolerance.
    func dueProviders(at date: Date) -> Set<Provider> {
        guard blockedReasons.isEmpty, changesInFlight == 0 else { return [] }
        return Set(Provider.allCases.filter { isDue($0, at: date) })
    }

    // MARK: - Lifecycle

    /// Fetch every allowed service once, then rely on the one-shot timer.
    func start() {
        guard !stopped, blockedReasons.isEmpty, changesInFlight == 0 else { return }
        guard inFlight == nil else { return }
        let providers = ordered(enabled)
        if providers.isEmpty {
            rescheduleTimer()
        } else {
            startBatch(providers)
        }
    }

    func shutdown() {
        stopped = true
        timer.cancel()
    }

    // MARK: - Requests

    /// Automatic requests only fetch providers already due; the user's forced
    /// requests skip the wait but still merge behind an in-flight batch.
    func request(_ providers: Set<Provider>, force: Bool) {
        guard !stopped else { return }
        let wanted = providers.intersection(enabled)
        guard !wanted.isEmpty else { return }

        if changesInFlight > 0 {
            if force { pendingForced.formUnion(wanted) }
            return
        }

        if force {
            if inFlight != nil {
                // Never run two cswap fetches at once: coalesce into one batch
                // immediately after the current batch finishes.
                pendingForced.formUnion(wanted)
                return
            }
            startBatch(ordered(wanted))
            return
        }

        guard blockedReasons.isEmpty else { return }
        if inFlight != nil { return }
        let due = wanted.filter { isDue($0, at: clock()) }
        if due.isEmpty {
            rescheduleTimer()
        } else {
            startBatch(ordered(due))
        }
    }

    func setEnabled(_ provider: Provider, _ isOn: Bool) {
        if isOn {
            guard !enabled.contains(provider) else { return }
            enabled.insert(provider)
            request([provider], force: true)
        } else {
            guard enabled.remove(provider) != nil else { return }
            deadlines.removeValue(forKey: provider)
            pendingForced.remove(provider)
            bumpGeneration(provider)
            advance()
        }
    }

    // MARK: - Change serialization and generations

    /// A user change (switch/remove/login) starts: no new fetch may begin
    /// until `endChange`, and responses started before it are invalidated.
    func beginChange(invalidating providers: Set<Provider>) {
        changesInFlight += 1
        for provider in providers {
            bumpGeneration(provider)
        }
        timer.cancel()
    }

    func endChange() {
        changesInFlight = max(0, changesInFlight - 1)
        guard changesInFlight == 0 else { return }
        advance()
    }

    /// Invalidate responses for providers whose accounts changed.
    func invalidate(_ providers: Set<Provider>) {
        for provider in providers {
            bumpGeneration(provider)
        }
    }

    // MARK: - Blocking

    func block(_ reason: PollBlockReason) {
        blockedReasons.insert(reason)
        timer.cancel()
    }

    func unblock(_ reason: PollBlockReason) {
        guard blockedReasons.remove(reason) != nil else { return }
        guard blockedReasons.isEmpty else { return }
        // One refresh of the allowed services, then resume the timer.
        request(Set(Provider.allCases).intersection(enabled), force: true)
    }

    // MARK: - Completion

    /// Records the batch outcome and returns the providers whose results may
    /// still be applied. Providers disabled or invalidated mid-flight are
    /// dropped; their deadline is left due so a later fresh fetch resumes.
    @discardableResult
    func complete(
        batch: PollBatch,
        results: [Provider: PollResult],
        at date: Date
    ) -> Set<Provider> {
        guard let current = inFlight, current.id == batch.id else { return [] }
        inFlight = nil

        var accepted: Set<Provider> = []
        for provider in current.providers {
            guard enabled.contains(provider) else { continue }
            guard generations[provider] == batch.generations[provider] else {
                // A change overtook this response: retry from a fresh fetch.
                deadlines[provider] = date
                continue
            }

            let result = results[provider] ?? PollResult(succeeded: false)
            if provider == .claude {
                if let schedule = result.schedule {
                    supportsClaudeSchedule = true
                    claudeSchedule = schedule
                } else if result.succeeded {
                    supportsClaudeSchedule = false
                    claudeSchedule = nil
                }
            }
            deadlines[provider] = nextDeadline(for: provider, at: date, result: result)
            if result.succeeded {
                lastSuccess[provider] = date
            }
            accepted.insert(provider)
        }

        advance()
        return accepted
    }

    // MARK: - Deadline calculation

    private func nextDeadline(for provider: Provider, at date: Date, result: PollResult) -> Date {
        let interval: TimeInterval
        switch provider {
        case .claude:
            if let schedule = result.schedule {
                interval = schedule.urgent ? timing.claudeUrgent : timing.claudeNormal
            } else if supportsClaudeSchedule {
                // A new CLI that failed still backs off at the normal cadence.
                interval = timing.claudeNormal
            } else {
                // Older CLI: cswap's own cache/limit still paces the fetch.
                interval = timing.claudeLegacy
            }
        case .chatgpt:
            interval = timing.chatgpt
        case .antigravity:
            interval = timing.antigravity
        }

        var next = date.addingTimeInterval(interval)
        if let retry = result.schedule?.retryNotBefore {
            // 429 or a longer provider restriction always wins.
            next = max(next, Date(timeIntervalSince1970: retry))
        }
        return next
    }

    // MARK: - Timer

    private func startBatch(_ providers: [Provider]) {
        guard !stopped else { return }
        let allowed = providers.filter { enabled.contains($0) }
        guard !allowed.isEmpty, changesInFlight == 0 else {
            advance()
            return
        }
        var snapshot: [Provider: Int] = [:]
        for provider in allowed {
            snapshot[provider] = generations[provider] ?? 0
        }
        let batch = PollBatch(id: nextBatchID, providers: ordered(allowed), generations: snapshot)
        nextBatchID += 1
        inFlight = batch
        timer.cancel()
        onFetch?(batch)
    }

    private func advance() {
        guard !stopped, !isBlocked, changesInFlight == 0, inFlight == nil else {
            timer.cancel()
            return
        }

        let forced = pendingForced.intersection(enabled)
        pendingForced.subtract(forced)
        if !forced.isEmpty {
            startBatch(ordered(forced))
            return
        }

        rescheduleTimer()
    }

    private func rescheduleTimer() {
        guard !stopped, blockedReasons.isEmpty, changesInFlight == 0, inFlight == nil else {
            timer.cancel()
            return
        }
        let active = enabled.compactMap { provider -> Date? in
            deadlines[provider]
        }
        guard let earliest = active.min() else {
            timer.cancel()
            return
        }
        let remaining = earliest.timeIntervalSince(clock())
        timer.schedule(at: earliest, tolerance: timing.tolerance(remaining: remaining)) { [weak self] in
            self?.timerFired()
        }
    }

    private func timerFired() {
        guard !stopped, blockedReasons.isEmpty, changesInFlight == 0, inFlight == nil else {
            timer.cancel()
            return
        }
        let now = clock()
        let due = ordered(enabled.filter { isDue($0, at: now) })
        if due.isEmpty {
            rescheduleTimer()
        } else {
            startBatch(due)
        }
    }

    // MARK: - Helpers

    private func ordered(_ providers: Set<Provider>) -> [Provider] {
        Provider.allCases.filter { providers.contains($0) }
    }

    private func ordered(_ providers: [Provider]) -> [Provider] {
        Provider.allCases.filter { providers.contains($0) }
    }

    private func bumpGeneration(_ provider: Provider) {
        generations[provider, default: 0] += 1
    }
}
