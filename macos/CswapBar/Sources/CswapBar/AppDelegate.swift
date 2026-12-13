import AppKit
import Combine
import SwiftUI

/// Owns the menu bar item and the panel.
///
/// An `NSPopover` rather than SwiftUI's `MenuBarExtra` window: the popover
/// stays attached under the menu bar item when its content grows or shrinks
/// (the MenuBarExtra window drifted down and left a see-through strip), and
/// it closes when another app is clicked instead of turning translucent.
final class AppDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    private let store = UsageStore()
    private var statusItem: NSStatusItem?
    private let popover = NSPopover()
    private var storeObserver: AnyCancellable?

    /// Rebuilt on every open and released on close, so no hosting view keeps
    /// laying out while the panel is hidden.
    private lazy var lifecycle = PopoverLifecycle<NSViewController>(
        makeContent: { [unowned self] in
            let hosting = NSHostingController(
                rootView: ContentView().environmentObject(self.store)
            )
            // Let the popover follow the SwiftUI content's size as it changes.
            hosting.sizingOptions = [.preferredContentSize]
            return hosting
        }
    )

    /// Compares the final menu bar input; identical values skip image work.
    private lazy var statusModel = MenuBarStatusModel { [weak self] input in
        self?.applyMenuBar(input)
    }

    /// Many store changes in one run-loop turn become one status item update.
    private lazy var statusCoalescer = MainLoopUpdateCoalescer { [weak self] in
        self?.updateStatusButton()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            button.target = self
            button.action = #selector(togglePopover(_:))
            button.imagePosition = .imageLeading
        }
        statusItem = item

        popover.behavior = .transient
        popover.animates = true
        popover.delegate = self

        updateStatusButton()
        storeObserver = store.objectWillChange.sink { [weak self] _ in
            // objectWillChange fires before the new values land; the coalescer
            // runs once on the next main-loop turn when they are final.
            self?.statusCoalescer.request()
        }
    }

    // MARK: - Lock and sleep

    private lazy var activityMonitor = ActivityMonitor(
        onBlock: { [weak self] reason in self?.store.blockPolling(reason) },
        onUnblock: { [weak self] reason in self?.store.unblockPolling(reason) }
    )

    func applicationWillFinishLaunching(_ notification: Notification) {
        activityMonitor.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        activityMonitor.stop()
        store.shutdownPolling()
    }

    /// The menu bar shows each selected service's vector icon followed by its
    /// usage percentages as a single template image (native Light/Dark tinting),
    /// or the Claude icon alone until a reading arrives.
    private func updateStatusButton() {
        guard statusItem?.button != nil else { return }
        statusModel.update(
            segments: store.menuBarSegments,
            spacing: store.menuBarSpacing
        )
    }

    private func applyMenuBar(_ input: MenuBarStatusModel.Input) {
        guard let button = statusItem?.button else { return }
        button.title = ""
        button.toolTip = "Claude Swap"

        if input.segments.isEmpty {
            button.image = ServiceProvider.claude.menuBarImage(size: 14)
        } else {
            button.image = ServiceProvider.menuBarCompositeImage(
                segments: input.segments, segmentGap: CGFloat(input.spacing)
            )
        }
    }

    /// Opening the app again (Finder, Spotlight) shows the panel.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !popover.isShown { togglePopover(nil) }
        return false
    }

    /// A menu bar app has no visible main menu, but text fields still need
    /// its Edit items for Cmd-C / Cmd-V / Cmd-A to work.
    static func makeMainMenu() -> NSMenu {
        let main = NSMenu()
        let editItem = NSMenuItem()
        main.addItem(editItem)
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        return main
    }

    @objc func togglePopover(_ sender: Any?) {
        // A close is still animating: reopen as soon as it finishes instead
        // of attaching content that the pending close would release.
        if lifecycle.isClosing {
            lifecycle.requestReopen()
            return
        }
        if popover.isShown {
            popover.performClose(sender)
            return
        }
        guard statusItem?.button != nil, lifecycle.open() else { return }
        showPopover()
    }

    private func showPopover() {
        guard let button = statusItem?.button,
              let content = lifecycle.content else { return }
        if popover.contentViewController !== content {
            popover.contentViewController = content
        }
        store.popoverOpened()
        NSApplication.shared.activate(ignoringOtherApps: true)
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        // AppKit can refuse a presentation without sending a close notification.
        guard popover.isShown else {
            popover.contentViewController = nil
            lifecycle.didClose()
            return
        }
        popover.contentViewController?.view.window?.makeKey()
    }

    // MARK: - NSPopoverDelegate

    func popoverWillClose(_ notification: Notification) {
        lifecycle.willClose()
    }

    func popoverDidClose(_ notification: Notification) {
        popover.contentViewController = nil
        guard lifecycle.didClose() else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self, !self.popover.isShown else { return }
            guard self.lifecycle.open() else { return }
            self.showPopover()
        }
    }
}

/// Creates a popover's content on open and releases it on close.
///
/// Closing and reopening can overlap (external click, menu bar re-click, a
/// quick second click); the pending close owns the old content and the new
/// open starts from a fresh instance instead of reusing a half-closed view.
final class PopoverLifecycle<Content: AnyObject> {
    private let makeContent: () -> Content
    private let discardContent: (Content) -> Void
    private(set) var content: Content?
    private(set) var isClosing = false
    private var reopenAfterClose = false
    private(set) var creations = 0
    private(set) var discards = 0

    init(
        makeContent: @escaping () -> Content,
        discardContent: @escaping (Content) -> Void = { _ in }
    ) {
        self.makeContent = makeContent
        self.discardContent = discardContent
    }

    var isAttached: Bool { content != nil }

    /// Attaches content unless a close is still running.
    @discardableResult
    func open() -> Bool {
        guard !isClosing else { return false }
        if content == nil {
            content = makeContent()
            creations += 1
        }
        return true
    }

    /// A click during the close animation asks for a fresh open afterwards.
    func requestReopen() {
        guard isClosing else { return }
        reopenAfterClose = true
    }

    func willClose() {
        isClosing = true
    }

    /// Drops the closed content and reports whether to reopen immediately.
    @discardableResult
    func didClose() -> Bool {
        isClosing = false
        if let content {
            self.content = nil
            discardContent(content)
            discards += 1
        }
        let reopen = reopenAfterClose
        reopenAfterClose = false
        return reopen
    }
}

/// The exact values that decide the menu bar image. Comparing the final input
/// avoids regenerating an identical image for every unrelated store change.
final class MenuBarStatusModel {
    struct Input: Equatable {
        let segments: [UsageStore.MenuBarSegment]
        let spacing: Int
    }

    private let render: (Input) -> Void
    private var lastInput: Input?
    private(set) var renderCount = 0

    init(render: @escaping (Input) -> Void) {
        self.render = render
    }

    /// Returns true only when the input differs and an image was regenerated.
    @discardableResult
    func update(segments: [UsageStore.MenuBarSegment], spacing: Int) -> Bool {
        let input = Input(segments: segments, spacing: spacing)
        guard input != lastInput else { return false }
        lastInput = input
        renderCount += 1
        render(input)
        return true
    }
}

/// Merges many `objectWillChange` notifications into one main-loop turn.
final class MainLoopUpdateCoalescer {
    private var scheduled = false
    private let schedule: (@escaping () -> Void) -> Void
    private let action: () -> Void
    private(set) var runCount = 0

    init(
        schedule: @escaping (@escaping () -> Void) -> Void = {
            DispatchQueue.main.async(execute: $0)
        },
        action: @escaping () -> Void
    ) {
        self.schedule = schedule
        self.action = action
    }

    func request() {
        guard !scheduled else { return }
        scheduled = true
        schedule { [weak self] in
            guard let self else { return }
            self.scheduled = false
            self.runCount += 1
            self.action()
        }
    }
}
