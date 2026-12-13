// 가짜 시계와 가짜 타이머로 서비스별 조회 주기와 요청 병합을 검증하는 시험

import XCTest
@testable import CswapBar

final class PollSchedulerTests: XCTestCase {

    // MARK: - Fixtures

    final class FakeClock {
        var now: Date

        init(_ start: Date) {
            now = start
        }

        func advance(_ seconds: TimeInterval) {
            now = now.addingTimeInterval(seconds)
        }
    }

    final class FakeTimer: PollTimerScheduling {
        private(set) var scheduledDate: Date?
        private(set) var scheduledTolerance: TimeInterval?
        private var action: (() -> Void)?

        func schedule(at date: Date, tolerance: TimeInterval, fire: @escaping () -> Void) {
            scheduledDate = date
            scheduledTolerance = tolerance
            action = fire
        }

        func cancel() {
            scheduledDate = nil
            scheduledTolerance = nil
            action = nil
        }

        func fireNow() {
            let pending = action
            cancel()
            pending?()
        }
    }

    final class Fixture {
        let start = Date(timeIntervalSince1970: 1_000_000)
        let clock: FakeClock
        let timer = FakeTimer()
        let scheduler: PollScheduler
        private(set) var batches: [PollBatch] = []

        init(enabled: Set<Provider> = Set(Provider.allCases), timing: PollTiming? = nil) {
            clock = FakeClock(start)
            var configured = timing ?? PollTiming()
            configured.toleranceFraction = 0
            configured.toleranceCap = 0
            let clock = self.clock
            scheduler = PollScheduler(
                enabled: enabled,
                timing: configured,
                clock: { clock.now },
                timer: timer
            )
            scheduler.onFetch = { [weak self] batch in
                self?.batches.append(batch)
            }
        }

        var nowOffset: TimeInterval { clock.now.timeIntervalSince(start) }

        func startScheduler() { scheduler.start() }

        func advanceTo(_ offset: TimeInterval) {
            clock.now = start.addingTimeInterval(offset)
        }

        func fire() { timer.fireNow() }

        @discardableResult
        func complete(
            _ batch: PollBatch,
            claude: PollResult = PollResult(succeeded: true),
            chatgpt: PollResult = PollResult(succeeded: true),
            antigravity: PollResult = PollResult(succeeded: true)
        ) -> Set<Provider> {
            var results: [Provider: PollResult] = [:]
            for provider in batch.providers {
                switch provider {
                case .claude: results[provider] = claude
                case .chatgpt: results[provider] = chatgpt
                case .antigravity: results[provider] = antigravity
                }
            }
            return scheduler.complete(batch: batch, results: results, at: clock.now)
        }

        func scheduledOffset() -> TimeInterval? {
            timer.scheduledDate.map { $0.timeIntervalSince(start) }
        }
    }

    private let normalClaude = PollResult(
        succeeded: true, schedule: ClaudeSchedule(urgent: false, retryNotBefore: nil)
    )

    // MARK: - B. Time

    func testInitialBatchAndFullSpecScheduleOnFakeClock() {
        let fixture = Fixture()
        fixture.startScheduler()

        XCTAssertEqual(fixture.batches.count, 1)
        XCTAssertEqual(fixture.batches[0].providers, [.claude, .chatgpt, .antigravity])
        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 180, accuracy: 0.001)

        let expected: [(TimeInterval, [Provider])] = [
            (180, [.claude]),
            (300, [.chatgpt]),
            (360, [.claude]),
            (540, [.claude]),
            (600, [.chatgpt, .antigravity]),
            (720, [.claude]),
            (900, [.claude, .chatgpt]),
            (1080, [.claude]),
            (1200, [.chatgpt, .antigravity]),
            (1260, [.claude]),
            (1440, [.claude]),
            (1500, [.chatgpt]),
            (1620, [.claude]),
            (1800, [.claude, .chatgpt, .antigravity]),
        ]

        var observed: [(TimeInterval, [Provider])] = []
        while fixture.nowOffset < 1800, let next = fixture.timer.scheduledDate,
              next <= fixture.start.addingTimeInterval(1800) {
            fixture.clock.now = next
            fixture.fire()
            let batch = fixture.batches[fixture.batches.count - 1]
            observed.append((fixture.nowOffset, batch.providers))
            fixture.complete(batch, claude: normalClaude)
        }

        XCTAssertEqual(observed.count, expected.count)
        for (got, want) in zip(observed, expected) {
            XCTAssertEqual(got.0, want.0, accuracy: 0.001)
            XCTAssertEqual(got.1, want.1)
        }
    }

    func testStartOnlyFetchesAllowedServices() {
        let fixture = Fixture(enabled: [.claude, .antigravity])
        fixture.startScheduler()
        XCTAssertEqual(fixture.batches.count, 1)
        XCTAssertEqual(fixture.batches[0].providers, [.claude, .antigravity])
    }

    func testNoFetchBeforeDeadline() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)

        fixture.advanceTo(179.999)
        XCTAssertFalse(fixture.scheduler.isDue(.claude, at: fixture.clock.now))
        fixture.advanceTo(180)
        XCTAssertTrue(fixture.scheduler.isDue(.claude, at: fixture.clock.now))
    }

    // MARK: - B. Exceptions

    func testUrgentCadenceAndRetryLimitPriority() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(
            fixture.batches[0],
            claude: PollResult(
                succeeded: true,
                schedule: ClaudeSchedule(urgent: true, retryNotBefore: nil)
            )
        )
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 60, accuracy: 0.001)

        fixture.advanceTo(60)
        fixture.fire()
        let retry = fixture.start.timeIntervalSince1970 + 500
        fixture.complete(
            fixture.batches[1],
            claude: PollResult(
                succeeded: true,
                schedule: ClaudeSchedule(urgent: true, retryNotBefore: retry)
            )
        )
        // The 429/longer restriction wins over the urgent 60-second cadence.
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 500, accuracy: 0.001)
    }

    func testLegacyCLIWithoutScheduleKeepsSixtySecondCheck() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(
            fixture.batches[0],
            claude: PollResult(succeeded: true, schedule: nil)
        )
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 60, accuracy: 0.001)

        fixture.advanceTo(60)
        fixture.fire()
        fixture.complete(
            fixture.batches[1],
            claude: PollResult(succeeded: true, schedule: nil)
        )
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 120, accuracy: 0.001)
    }

    func testFailureMovesDeadlineForwardInsteadOfRetryingImmediately() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)

        fixture.advanceTo(180)
        fixture.fire()
        fixture.complete(
            fixture.batches[1],
            claude: PollResult(succeeded: false, schedule: nil)
        )

        // The new CLI already proved schedule support, so a failure backs off
        // at the normal 180 seconds, not the legacy 60.
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 360, accuracy: 0.001)
        XCTAssertGreaterThan(fixture.scheduledOffset() ?? 0, fixture.nowOffset)
    }

    func testForcedRefreshIgnoresDeadlineAndRestartsFromCompletion() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 180, accuracy: 0.001)

        fixture.advanceTo(100)
        fixture.scheduler.request([.claude], force: true)
        XCTAssertEqual(fixture.batches.count, 2)
        fixture.complete(fixture.batches[1], claude: normalClaude)

        // Completion at 100 starts the next automatic deadline at 280.
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 280, accuracy: 0.001)
    }

    func testForcedRequestsMergeBehindInFlightBatch() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.scheduler.request([.claude], force: true)
        fixture.scheduler.request([.claude], force: true)
        XCTAssertEqual(fixture.batches.count, 1, "in-flight duplicate must be dropped")

        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.batches.count, 2, "merged user request runs once")
        XCTAssertEqual(fixture.batches[1].providers, [.claude])

        fixture.complete(fixture.batches[1], claude: normalClaude)
        XCTAssertEqual(fixture.batches.count, 2, "no extra request after the merge")
    }

    func testOtherServiceCompletionDoesNotShiftClaudeDeadline() {
        let fixture = Fixture()
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 180, accuracy: 0.001)

        fixture.advanceTo(50)
        fixture.scheduler.request([.chatgpt], force: true)
        fixture.complete(fixture.batches[1])
        // ChatGPT now ends at 350, but Claude still ends at 180.
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 180, accuracy: 0.001)
    }

    func testProviderDisableThenEnable() {
        let fixture = Fixture()
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.scheduler.deadlines[.chatgpt]?.timeIntervalSince(fixture.start) ?? -1,
                       300, accuracy: 0.001)

        fixture.scheduler.setEnabled(.chatgpt, false)
        XCTAssertNil(fixture.scheduler.deadlines[.chatgpt])
        XCTAssertEqual(fixture.scheduledOffset() ?? -1, 180, accuracy: 0.001)

        fixture.scheduler.setEnabled(.chatgpt, true)
        XCTAssertEqual(fixture.batches.count, 2)
        XCTAssertEqual(fixture.batches[1].providers, [.chatgpt])
        fixture.complete(fixture.batches[1])
        XCTAssertEqual(fixture.scheduler.deadlines[.chatgpt]?.timeIntervalSince(fixture.start) ?? -1,
                       300, accuracy: 0.001)
    }

    // MARK: - B. Serialization, merging, generations, blocking

    func testChangeSerializesWithFetchAndMergesRefresh() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        let first = fixture.batches[0]

        fixture.scheduler.beginChange(invalidating: [.claude])
        fixture.scheduler.request([.claude], force: true)
        XCTAssertEqual(fixture.batches.count, 1, "no fetch may start during a change")

        let accepted = fixture.complete(first, claude: normalClaude)
        XCTAssertTrue(accepted.isEmpty, "pre-change response must be dropped")
        XCTAssertEqual(fixture.batches.count, 1)
        XCTAssertNil(fixture.scheduler.lastSuccess[.claude])

        fixture.scheduler.endChange()
        XCTAssertEqual(fixture.batches.count, 2, "merged refresh runs after the change")
        fixture.complete(fixture.batches[1], claude: normalClaude)
        XCTAssertEqual(fixture.scheduler.lastSuccess[.claude], fixture.clock.now)
    }

    func testInvalidatedResponseIsDiscardedAndRetried() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        let first = fixture.batches[0]

        fixture.scheduler.invalidate([.claude])
        let accepted = fixture.complete(first, claude: normalClaude)
        XCTAssertTrue(accepted.isEmpty)
        XCTAssertNil(fixture.scheduler.lastSuccess[.claude])

        // The discarded provider is due again, so the timer is set for now.
        XCTAssertEqual(fixture.timer.scheduledDate, fixture.clock.now)
    }

    func testDisablingMidFlightDropsThatResponseOnly() {
        let fixture = Fixture()
        fixture.startScheduler()
        let first = fixture.batches[0]
        fixture.scheduler.setEnabled(.chatgpt, false)

        let accepted = fixture.complete(first, claude: normalClaude)
        XCTAssertFalse(accepted.contains(.chatgpt))
        XCTAssertTrue(accepted.contains(.claude))
        XCTAssertNil(fixture.scheduler.deadlines[.chatgpt])
        XCTAssertNotNil(fixture.scheduler.lastSuccess[.claude])
    }

    func testBlockReasonsSuspendAutomationAndResumeOnce() {
        let fixture = Fixture()
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.scheduler.block(.screenLocked)
        XCTAssertTrue(fixture.scheduler.isBlocked)
        XCTAssertNil(fixture.timer.scheduledDate)

        fixture.advanceTo(2_000)
        fixture.scheduler.request([.claude], force: false)
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.scheduler.block(.systemAsleep)
        fixture.scheduler.unblock(.screenLocked)
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.scheduler.unblock(.systemAsleep)
        XCTAssertEqual(fixture.batches.count, 2, "last release refreshes once")
        XCTAssertEqual(fixture.batches[1].providers, [.claude, .chatgpt, .antigravity])
        fixture.complete(fixture.batches[1], claude: normalClaude)
    }

    func testRelockDuringFetchDefersQueuedWake() {
        let f = Fixture(enabled: [.claude])
        f.startScheduler()
        f.scheduler.block(.screenLocked)
        f.scheduler.unblock(.screenLocked)
        f.scheduler.block(.systemAsleep)
        f.complete(f.batches[0], claude: normalClaude)
        XCTAssertEqual(f.batches.count, 1)
        f.scheduler.unblock(.systemAsleep)
        XCTAssertEqual(f.batches.count, 2)
    }

    func testReturningToLegacyCLIUsesMinuteChecks() {
        let f = Fixture(enabled: [.claude])
        f.startScheduler()
        f.complete(f.batches[0], claude: normalClaude)
        f.scheduler.request([.claude], force: true)
        f.complete(f.batches[1])
        XCTAssertEqual(f.scheduledOffset(), 60)
    }

    func testUserForceIsAllowedWhileAutomaticIsBlocked() {
        let fixture = Fixture(enabled: [.claude])
        fixture.startScheduler()
        fixture.complete(fixture.batches[0], claude: normalClaude)

        fixture.scheduler.block(.screenLocked)
        fixture.scheduler.request([.claude], force: true)
        XCTAssertEqual(fixture.batches.count, 2)

        fixture.complete(fixture.batches[1], claude: normalClaude)
    }

    // MARK: - Timing helper and decoding

    func testToleranceIsTenPercentCappedAtFifteenSeconds() {
        XCTAssertEqual(PollTiming().tolerance(remaining: 50), 5, accuracy: 0.001)
        XCTAssertEqual(PollTiming().tolerance(remaining: 100), 10, accuracy: 0.001)
        XCTAssertEqual(PollTiming().tolerance(remaining: 200), 15, accuracy: 0.001)
        XCTAssertEqual(PollTiming().tolerance(remaining: -3), 0, accuracy: 0.001)
    }

    func testAccountListDecodesOptionalClaudeSchedule() throws {
        let payload = """
        {"activeAccountNumber":1,"accounts":[],
         "schedule":{"urgent":true,"retryNotBefore":1760000000}}
        """
        let list = try JSONDecoder().decode(
            AccountList.self, from: Data(payload.utf8)
        )
        XCTAssertEqual(
            list.schedule,
            ClaudeSchedule(urgent: true, retryNotBefore: 1_760_000_000)
        )

        let legacy = try JSONDecoder().decode(
            AccountList.self, from: Data(#"{"accounts":[]}"#.utf8)
        )
        XCTAssertNil(legacy.schedule)
    }

    func testClaudeScheduleRoundTrips() throws {
        let schedule = ClaudeSchedule(urgent: false, retryNotBefore: 1_760_000_000)
        let data = try JSONEncoder().encode(schedule)
        let decoded = try JSONDecoder().decode(ClaudeSchedule.self, from: data)
        XCTAssertEqual(decoded, schedule)
    }
}
