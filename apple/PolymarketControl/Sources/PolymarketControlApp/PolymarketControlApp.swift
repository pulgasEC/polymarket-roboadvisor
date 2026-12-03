import SwiftUI

@main
struct PolymarketControlApp: App {
    #if os(iOS)
    @UIApplicationDelegateAdaptor(ControlAppDelegate.self) private var appDelegate
    #endif
    private let store = ControlStore(relay: CloudKitRelay())

    var body: some Scene {
        WindowGroup {
            TerminalShell(store: store)
                #if os(iOS)
                .tint(AppPalette.graphiteIndigo.accent)
                #endif
        }
    }
}
