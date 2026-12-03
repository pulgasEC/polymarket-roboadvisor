import SwiftUI

enum AppPalette: String, CaseIterable, Identifiable {
    case graphiteIndigo, graphiteEmerald, warmObsidian
    var id: String { rawValue }
    var name: String {
        switch self { case .graphiteIndigo: "Graphite Indigo"; case .graphiteEmerald: "Graphite Emerald"; case .warmObsidian: "Warm Obsidian" }
    }
    var accent: Color {
        switch self { case .graphiteIndigo: Color(red: 0.46, green: 0.42, blue: 1.0); case .graphiteEmerald: Color(red: 0.18, green: 0.78, blue: 0.58); case .warmObsidian: Color(red: 0.94, green: 0.57, blue: 0.32) }
    }
    var background: Color {
        switch self { case .graphiteIndigo: Color(red: 0.035, green: 0.04, blue: 0.065); case .graphiteEmerald: Color(red: 0.03, green: 0.055, blue: 0.05); case .warmObsidian: Color(red: 0.065, green: 0.045, blue: 0.04) }
    }
    var surface: Color {
        switch self { case .graphiteIndigo: Color(red: 0.075, green: 0.08, blue: 0.12); case .graphiteEmerald: Color(red: 0.065, green: 0.105, blue: 0.09); case .warmObsidian: Color(red: 0.12, green: 0.075, blue: 0.06) }
    }
}

enum AppTheme {
    static let profit = Color(red: 0.28, green: 0.86, blue: 0.55)
    static let loss = Color(red: 1.0, green: 0.32, blue: 0.36)
    static let warning = Color(red: 1.0, green: 0.72, blue: 0.28)
    static let primary = Color.white
    static let secondary = Color.white.opacity(0.62)
    static let tertiary = Color.white.opacity(0.38)
    static let radius: CGFloat = 24
    static let mono = Font.system(.caption, design: .monospaced)
    static let numeric = Font.system(.title2, design: .rounded).weight(.bold)
    static func pnlColor(_ value: Double?) -> Color { guard let value else { return secondary }; return value > 0.005 ? profit : value < -0.005 ? loss : secondary }
    static func statusColor(paused: Bool, stale: Bool, fatal: Bool) -> Color { fatal ? loss : stale ? warning : paused ? warning : profit }
}

struct AppCard<Content: View>: View {
    let palette: AppPalette; let content: Content
    init(palette: AppPalette, @ViewBuilder content: () -> Content) { self.palette = palette; self.content = content() }
    var body: some View { content.padding(18).frame(maxWidth: .infinity, alignment: .leading).background(palette.surface.opacity(0.92)).clipShape(RoundedRectangle(cornerRadius: AppTheme.radius, style: .continuous)).overlay(RoundedRectangle(cornerRadius: AppTheme.radius).stroke(.white.opacity(0.06), lineWidth: 1)) }
}

struct StatusPill: View {
    let text: String; let color: Color
    var body: some View { Text(text).font(.caption.weight(.bold)).textCase(.uppercase).padding(.horizontal, 10).padding(.vertical, 6).foregroundStyle(color).background(color.opacity(0.14)).clipShape(Capsule()) }
}

struct MetricTile: View {
    let label: String; let value: String; let color: Color
    var body: some View { VStack(alignment: .leading, spacing: 7) { Text(label).font(.caption).foregroundStyle(AppTheme.secondary); Text(value).font(AppTheme.numeric).foregroundStyle(color).lineLimit(1).minimumScaleFactor(0.7) }.frame(maxWidth: .infinity, alignment: .leading) }
}

struct EquityChart: View {
    let values: [Double]; let accent: Color
    var body: some View {
        GeometryReader { geo in
            if values.count >= 2, let min = values.min(), let max = values.max(), max > min {
                let points = values.enumerated().map { CGPoint(x: geo.size.width * CGFloat($0.offset) / CGFloat(values.count - 1), y: geo.size.height * (1 - CGFloat(($0.element - min) / (max - min)))) }
                ZStack {
                    Path { path in path.move(to: CGPoint(x: 0, y: geo.size.height)); points.forEach { path.addLine(to: $0) }; path.addLine(to: CGPoint(x: geo.size.width, y: geo.size.height)); path.closeSubpath() }.fill(accent.opacity(0.18))
                    Path { path in points.enumerated().forEach { $0.offset == 0 ? path.move(to: $0.element) : path.addLine(to: $0.element) } }.stroke(accent, style: StrokeStyle(lineWidth: 3, lineCap: .round, lineJoin: .round))
                }
            } else { ContentUnavailableView("No equity history", systemImage: "chart.xyaxis.line", description: Text("A chart will appear after the runtime records more data.")) }
        }
    }
}

func fmtMoney(_ value: Double?) -> String { guard let value else { return "—" }; return value.formatted(.currency(code: "USD").precision(.fractionLength(2))) }
func fmtPnl(_ value: Double?) -> String { guard let value else { return "—" }; return (value >= 0 ? "+" : "") + value.formatted(.currency(code: "USD").precision(.fractionLength(2))) }
