import AppKit
import SwiftUI

/// Reports whether the hosting window is ordered in. The menu-bar panel's
/// window is kept alive when dismissed, so SwiftUI's onAppear/onDisappear
/// are not a reliable signal; the window's isVisible is. (Occlusion is not:
/// ordering a window in does not reliably post an occlusion change.)
struct WindowVisibilityReader: NSViewRepresentable {
    let onChange: @MainActor (Bool) -> Void

    func makeNSView(context: Context) -> VisibilityView {
        let view = VisibilityView()
        view.onChange = onChange
        return view
    }

    func updateNSView(_ view: VisibilityView, context: Context) {
        view.onChange = onChange
    }
}

final class VisibilityView: NSView {
    var onChange: (@MainActor (Bool) -> Void)?
    // Only touched on the main thread; nonisolated so deinit can remove them.
    nonisolated(unsafe) private var observers: [NSObjectProtocol] = []
    nonisolated(unsafe) private var visibleKVO: NSKeyValueObservation?

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
        visibleKVO = nil
        guard let window else { return }
        visibleKVO = window.observe(\.isVisible) { [weak self] _, _ in
            DispatchQueue.main.async { self?.report() }
        }
        observers.append(NotificationCenter.default.addObserver(
            forName: NSWindow.willCloseNotification, object: window, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.report(closing: true) }
            })
        report()
    }

    private func report(closing: Bool = false) {
        let onScreen = !closing && (window?.isVisible ?? false)
        // Deferred: this can fire during a SwiftUI update, where state must not change.
        DispatchQueue.main.async { [onChange] in onChange?(onScreen) }
    }

    deinit {
        observers.forEach(NotificationCenter.default.removeObserver)
    }
}
