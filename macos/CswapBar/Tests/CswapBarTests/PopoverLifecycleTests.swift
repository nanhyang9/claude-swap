// 팝오버 30회 수명과 메뉴바 이미지 입력 병합·계정 펼침 보존을 검증하는 시험

import AppKit
import XCTest
@testable import CswapBar

final class PopoverLifecycleTests: XCTestCase {

    // MARK: - Popover lifecycle

    func testThirtyOpenCloseCyclesLeaveNoContentBehind() {
        var live: [NSObject] = []
        var discarded = 0
        let lifecycle = PopoverLifecycle<NSObject>(
            makeContent: {
                let content = NSObject()
                live.append(content)
                return content
            },
            discardContent: { content in
                live.removeAll { $0 === content }
                discarded += 1
            }
        )

        for _ in 0..<30 {
            XCTAssertTrue(lifecycle.open())
            XCTAssertTrue(lifecycle.isAttached)
            XCTAssertEqual(live.count, 1)

            lifecycle.willClose()
            XCTAssertFalse(lifecycle.didClose())
            XCTAssertFalse(lifecycle.isAttached)
            XCTAssertEqual(live.count, 0)
        }

        XCTAssertEqual(lifecycle.creations, 30)
        XCTAssertEqual(lifecycle.discards, 30)
        XCTAssertEqual(discarded, 30)
        XCTAssertNil(lifecycle.content)
    }

    func testQuickReopenDuringCloseGetsFreshContent() {
        var created: [NSObject] = []
        let lifecycle = PopoverLifecycle<NSObject>(
            makeContent: {
                let content = NSObject()
                created.append(content)
                return content
            }
        )

        XCTAssertTrue(lifecycle.open())
        let first = created[0]
        lifecycle.willClose()
        lifecycle.requestReopen()

        // Reopening before the close finishes must wait for the close.
        XCTAssertFalse(lifecycle.open())
        XCTAssertTrue(lifecycle.didClose(), "pending click reopens after close")

        XCTAssertTrue(lifecycle.open())
        XCTAssertEqual(created.count, 2)
        XCTAssertFalse(created[1] === first, "transient view state is not reused")
    }

    func testClosingDiscardsTransientEditingState() {
        var isEditing = false
        let lifecycle = PopoverLifecycle<NSObject>(
            makeContent: { isEditing = true; return NSObject() },
            discardContent: { _ in isEditing = false }
        )

        XCTAssertTrue(lifecycle.open())
        XCTAssertTrue(isEditing)
        lifecycle.willClose()
        XCTAssertFalse(lifecycle.didClose())
        XCTAssertFalse(isEditing, "a closed view cannot keep an editor alive")

        XCTAssertTrue(lifecycle.open())
        XCTAssertTrue(isEditing, "reopening starts a clean editor")
    }

    // MARK: - Menu bar image input

    private let claude = UsageStore.MenuBarSegment(
        provider: .claude, label: nil, text: "42%"
    )
    private let gemini = UsageStore.MenuBarSegment(
        provider: .gemini, label: nil, text: "18/7%"
    )

    func testIdenticalSegmentsAndSpacingSkipImageRendering() {
        var inputs: [MenuBarStatusModel.Input] = []
        var images: [NSImage] = []
        let model = MenuBarStatusModel { input in
            inputs.append(input)
            // The production closure draws the composite menu bar image here.
            images.append(NSImage(size: NSSize(width: 1, height: 1)))
        }

        XCTAssertTrue(model.update(segments: [claude, gemini], spacing: 8))
        XCTAssertEqual(model.renderCount, 1)

        // Unrelated state changes still deliver the same final values.
        XCTAssertFalse(model.update(segments: [claude, gemini], spacing: 8))
        XCTAssertFalse(model.update(segments: [claude, gemini], spacing: 8))
        XCTAssertEqual(model.renderCount, 1)
        XCTAssertEqual(inputs.count, 1)
        XCTAssertEqual(images.count, 1, "identical inputs did not create images")
    }

    func testEachFinalInputChangeRendersOnce() {
        let model = MenuBarStatusModel { _ in }

        XCTAssertTrue(model.update(segments: [claude], spacing: 8))
        XCTAssertTrue(model.update(segments: [claude], spacing: 10))
        XCTAssertEqual(model.renderCount, 2, "spacing alone regenerates once")

        // Order and visibility are part of the segments themselves.
        XCTAssertTrue(model.update(segments: [gemini, claude], spacing: 10))
        XCTAssertTrue(model.update(segments: [gemini], spacing: 10))
        XCTAssertTrue(model.update(segments: [], spacing: 10))
        XCTAssertEqual(model.renderCount, 5, "empty state still renders the fallback icon")

        XCTAssertFalse(model.update(segments: [], spacing: 10))
        XCTAssertEqual(model.renderCount, 5)
    }

    func testTemplateImagesStayTemplate() {
        let icon = ServiceProvider.claude.menuBarImage(size: 14)
        XCTAssertTrue(icon.isTemplate)

        let composite = ServiceProvider.menuBarCompositeImage(
            segments: [claude], segmentGap: 8
        )
        XCTAssertTrue(composite.isTemplate, "Light/Dark tinting relies on template images")
    }

    // MARK: - Main-loop coalescing

    func testManyStoreChangesCoalesceIntoOneMainLoopUpdate() {
        var pending: (() -> Void)?
        var runs = 0
        let coalescer = MainLoopUpdateCoalescer(
            schedule: { pending = $0 },
            action: { runs += 1 }
        )

        coalescer.request()
        coalescer.request()
        coalescer.request()
        XCTAssertEqual(runs, 0, "nothing runs synchronously")
        XCTAssertNotNil(pending)

        let first = pending
        pending = nil
        first?()
        XCTAssertEqual(runs, 1)
        XCTAssertEqual(coalescer.runCount, 1)

        coalescer.request()
        let second = pending
        pending = nil
        second?()
        XCTAssertEqual(runs, 2)
    }

    // MARK: - Account expansion

    func testExpansionOverridesSurviveViewRecreation() {
        var state = AccountExpansionState()
        let key = "person@example.com|org"

        XCTAssertTrue(state.isExpanded(key, active: true), "active account starts open")
        XCTAssertFalse(state.isExpanded(key, active: false))

        state.setExpanded(key, false)
        XCTAssertFalse(state.isExpanded(key, active: true))

        state.setExpanded(key, true)
        XCTAssertTrue(state.isExpanded(key, active: false), "explicit choice wins")
        XCTAssertFalse(state.isExpanded("other|org", active: false))
    }
}
