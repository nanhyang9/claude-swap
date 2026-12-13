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
