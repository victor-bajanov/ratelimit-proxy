import AppKit
import SwiftUI

// Panel redraw test. Hosts the real PanelView in a window and feeds the shared
// Poller's store fake polls. A dismissed menu-bar panel stays alive, so if it
// keeps redrawing its charts on every poll, any memory Swift Charts holds on
// to per redraw piles up all day (a 5 GB footprint after a week, Dec 2026).
// A hidden panel must not rebuild its charts; a shown one must stay live.

@MainActor
func pump(_ seconds: TimeInterval) {
    // Dispatch events as NSApplication.run would: window occlusion changes
    // arrive as window-server events, not plain run-loop sources.
    let deadline = Date().addingTimeInterval(seconds)
    while Date() < deadline {
        if let event = NSApp.nextEvent(matching: .any, until: deadline,
                                       inMode: .default, dequeue: true) {
            NSApp.sendEvent(event)
        }
    }
}

nonisolated(unsafe) var failures = 0
func check(_ ok: Bool, _ msg: String) {
    print((ok ? "ok   " : "FAIL ") + msg)
    if !ok { failures += 1 }
}

@MainActor
struct Harness {
    let window: NSWindow
    let label: NSWindow
    var clock = Date()
    var tick = 0

    init() {
        window = NSWindow(contentRect: NSRect(x: 200, y: 200, width: 380, height: 800),
                          styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = NSHostingView(rootView: PanelView())
        // The menu-bar sparkline, standing in for the status item.
        label = NSWindow(contentRect: NSRect(x: 650, y: 200, width: 120, height: 22),
                         styleMask: [.borderless], backing: .buffered, defer: false)
        label.isReleasedWhenClosed = false
        label.contentView = NSHostingView(rootView: MenuBarLabel())
        label.orderFront(nil)
    }

    /// One fake poll with changing values, five seconds after the last.
    mutating func poll() {
        tick += 1
        clock = clock.addingTimeInterval(5)
        var values: [Metric: Double] = [:]
        for m in Metric.allCases { values[m] = Double(tick % 37) * 10 }
        Poller.shared.store.record(RatesSnapshot(values: values), at: clock, pollInterval: 5)
        pump(0.03)
        if window.isVisible { window.displayIfNeeded() }
        label.displayIfNeeded()
    }

    mutating func polls(_ n: Int) { for _ in 0..<n { poll() } }
}

@MainActor
func run() {
    NSApplication.shared.setActivationPolicy(.accessory)
    NSApplication.shared.finishLaunching()
    var h = Harness()
    Poller.shared.store.removeAll()
    h.polls(60)

    h.window.orderFront(nil)
    pump(0.5)
    var before = RenderCount.groupChartBodies
    h.polls(20)
    check(RenderCount.groupChartBodies - before >= 20,
          "shown panel redraws its charts on each poll (\(RenderCount.groupChartBodies - before) chart redraws over 20 polls)")

    h.window.orderOut(nil)
    pump(1.0)
    before = RenderCount.groupChartBodies
    let labelBefore = RenderCount.menuBarLabelBodies
    h.polls(100)
    check(RenderCount.groupChartBodies == before,
          "hidden panel does not redraw its charts (\(RenderCount.groupChartBodies - before) chart redraws over 100 polls)")
    check(RenderCount.menuBarLabelBodies - labelBefore >= 100,
          "menu-bar sparkline still redraws on each poll while the panel is hidden (\(RenderCount.menuBarLabelBodies - labelBefore) over 100 polls)")

    before = RenderCount.groupChartBodies
    h.window.orderFront(nil)
    pump(0.5)
    h.window.displayIfNeeded()
    check(RenderCount.groupChartBodies > before,
          "reopened panel redraws with the latest data")

    before = RenderCount.groupChartBodies
    h.polls(10)
    check(RenderCount.groupChartBodies - before >= 10, "reopened panel is live again")
}

MainActor.assumeIsolated { run() }
print(failures == 0 ? "all panel checks passed" : "\(failures) panel check(s) failed")
exit(failures == 0 ? 0 : 1)
