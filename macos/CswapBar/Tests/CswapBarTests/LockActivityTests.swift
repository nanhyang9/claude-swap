// 잠금·절전·세션 사유 조합이 자동 조회를 멈추고 마지막 해제에서 한 번만 복귀하는지 검증하는 시험

import XCTest
@testable import CswapBar

final class LockActivityTests: XCTestCase {

    // MARK: - Fixtures

    final class FakeClock {
        var now = Date(timeIntervalSince1970: 1_000_000)

        func advance(_ seconds: TimeInterval) {
            now = now.addingTimeInterval(seconds)
        }
    }

    final class FakeTimer: PollTimerScheduling {
        private(set) var scheduledDate: Date?
        private var action: (() -> Void)?

        func schedule(at date: Date, tolerance: TimeInterval, fire: @escaping () -> Void) {
            scheduledDate = date
            action = fire
        }

        func cancel() {
            scheduledDate = nil
            action = nil
        }
    }

    final class Fixture {
        let clock = FakeClock()
        let timer = FakeTimer()
        let scheduler: PollScheduler
        let monitor: ActivityMonitor
        private(set) var batches: [PollBatch] = []

        init(enabled: Set<Provider> = Set(Provider.allCases)) {
            var timing = PollTiming()
            timing.toleranceFraction = 0
            timing.toleranceCap = 0
            let clock = self.clock
            scheduler = PollScheduler(
                enabled: enabled,
                timing: timing,
                clock: { clock.now },
                timer: timer
            )
            let scheduler = self.scheduler
            monitor = ActivityMonitor(
                onBlock: { scheduler.block($0) },
                onUnblock: { scheduler.unblock($0) }
            )
            scheduler.onFetch = { [weak self] batch in
                self?.batches.append(batch)
            }
        }

        /// Starts the scheduler and completes the initial all-service batch.
        func startAndCompleteInitial() {
            scheduler.start()
            XCTAssertEqual(batches.count, 1)
            complete(batches[0])
        }

        func complete(_ batch: PollBatch) {
            var results: [Provider: PollResult] = [:]
            for provider in batch.providers {
                results[provider] = PollResult(succeeded: true)
            }
            scheduler.complete(batch: batch, results: results, at: clock.now)
        }
    }

    // MARK: - Combined reasons

    func testEveryReasonKeepsPollingBlockedUntilTheLastRelease() {
        let fixture = Fixture()
        fixture.startAndCompleteInitial()
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.monitor.handle(.screensSlept)
        fixture.monitor.handle(.screenLocked)
        fixture.monitor.handle(.systemWillSleep)
        fixture.monitor.handle(.sessionResignedActive)

        XCTAssertTrue(fixture.scheduler.isBlocked)
        XCTAssertNil(fixture.timer.scheduledDate)

        // Automatic requests stay suppressed while blocked.
        fixture.scheduler.request([.claude], force: false)
        XCTAssertEqual(fixture.batches.count, 1)

        // Wake clears sleep, but the login is still locked and the session
        // is still inactive, so no fetch may start.
        fixture.monitor.handle(.systemDidWake)
        fixture.monitor.handle(.screensWoke)
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.monitor.handle(.sessionBecameActive)
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.monitor.handle(.screenUnlocked)
        XCTAssertEqual(fixture.batches.count, 2, "last release refreshes once")
        XCTAssertEqual(fixture.batches[1].providers, [.claude, .chatgpt, .antigravity])
        XCTAssertFalse(fixture.scheduler.isBlocked)

        fixture.complete(fixture.batches[1])
        XCTAssertNotNil(fixture.timer.scheduledDate, "reservation resumes after release")
    }

    func testWakeWhileStillLockedDoesNotRefresh() {
        let fixture = Fixture()
        fixture.startAndCompleteInitial()

        fixture.monitor.handle(.screenLocked)
        fixture.monitor.handle(.screensSlept)
        fixture.monitor.handle(.screensWoke)
        fixture.monitor.handle(.systemDidWake)
        fixture.monitor.handle(.screensWoke)

        XCTAssertEqual(fixture.batches.count, 1, "display wake is not unlock")
        XCTAssertTrue(fixture.scheduler.isBlocked)

        fixture.monitor.handle(.screenUnlocked)
        XCTAssertEqual(fixture.batches.count, 2)
    }

    func testDuplicateWakeNotificationsRefreshOnlyOnce() {
        let fixture = Fixture()
        fixture.startAndCompleteInitial()

        fixture.monitor.handle(.systemWillSleep)
        fixture.monitor.handle(.systemWillSleep)
        fixture.monitor.handle(.systemDidWake)
        XCTAssertEqual(fixture.batches.count, 2)

        // Repeated wake notifications have no remaining reason to release.
        fixture.monitor.handle(.systemDidWake)
        fixture.monitor.handle(.systemDidWake)
        XCTAssertEqual(fixture.batches.count, 2)

        fixture.complete(fixture.batches[1])
        XCTAssertNotNil(fixture.timer.scheduledDate)
    }

    func testLoginLockRaceReleasesOnlyAfterBothSignalsClear() {
        let fixture = Fixture()
        fixture.startAndCompleteInitial()

        fixture.monitor.handle(.sessionResignedActive)
        fixture.monitor.handle(.screenLocked)
        fixture.monitor.handle(.screenUnlocked)

        XCTAssertEqual(fixture.batches.count, 1, "session is still inactive")
        fixture.monitor.handle(.sessionBecameActive)
        XCTAssertEqual(fixture.batches.count, 2)

        // A later lock/unlock cycle refreshes once more.
        fixture.complete(fixture.batches[1])
        fixture.monitor.handle(.screenLocked)
        fixture.monitor.handle(.screenUnlocked)
        XCTAssertEqual(fixture.batches.count, 3)
    }

    func testCompletionWhileBlockedDoesNotReschedule() {
        let fixture = Fixture()
        fixture.scheduler.start()
        let inFlight = fixture.batches[0]

        fixture.monitor.handle(.screenLocked)
        fixture.monitor.handle(.screensSlept)
        fixture.complete(inFlight)

        XCTAssertNil(fixture.timer.scheduledDate, "blocked completion must not arm a timer")
        XCTAssertEqual(fixture.batches.count, 1)

        fixture.monitor.handle(.screenUnlocked)
        XCTAssertEqual(fixture.batches.count, 1, "display is still asleep")

        fixture.monitor.handle(.screensWoke)
        XCTAssertEqual(fixture.batches.count, 2)
    }

    // MARK: - Lifecycle

    func testStartRegistersOnceAndStopRemovesEveryObserver() {
        let fixture = Fixture()

        fixture.monitor.start()
        XCTAssertTrue(fixture.monitor.isWatching)
        XCTAssertEqual(fixture.monitor.observerCount, 8)

        fixture.monitor.start()
        XCTAssertEqual(fixture.monitor.observerCount, 8, "start is idempotent")

        fixture.monitor.stop()
        XCTAssertFalse(fixture.monitor.isWatching)
        XCTAssertEqual(fixture.monitor.observerCount, 0)

        fixture.monitor.stop()
        XCTAssertEqual(fixture.monitor.observerCount, 0)
    }

    func testTerminationCancelsObserversAndTimer() {
        let fixture = Fixture()
        fixture.startAndCompleteInitial()
        fixture.monitor.start()

        fixture.monitor.handle(.screenLocked)
        fixture.monitor.stop()
        fixture.scheduler.shutdown()

        XCTAssertEqual(fixture.monitor.observerCount, 0)
        XCTAssertNil(fixture.timer.scheduledDate)

        // Later signals cannot restart the stopped scheduler.
        fixture.monitor.handle(.screenUnlocked)
        XCTAssertEqual(fixture.batches.count, 1)
    }
}
