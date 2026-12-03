import SwiftUI

/// Legacy entry points kept for package tests; the iOS app uses TerminalShell.
public struct DashboardView: View {
    @ObservedObject var store: ControlStore
    public init(store: ControlStore) { self.store = store }
    public var body: some View { TerminalShell(store: store) }
}

public struct TradingDetailView: View {
    let snapshot: ControlSnapshot
    public init(snapshot: ControlSnapshot) { self.snapshot = snapshot }
    public var body: some View { PositionsView(snapshot: snapshot, palette: .graphiteIndigo) }
}

public struct MarketSearchView: View {
    @ObservedObject var store: ControlStore
    public init(store: ControlStore) { self.store = store }
    public var body: some View { MarketsView(store: store, palette: .graphiteIndigo) }
}
