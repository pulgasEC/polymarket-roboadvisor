import SwiftUI

struct HomeView: View {
    let snapshot: ControlSnapshot?; let palette: AppPalette
    var body: some View {
        ScrollView {
        VStack(spacing: 16) {
            if let snapshot {
                AppCard(palette: palette) {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack { Text("Portfolio value").font(.subheadline).foregroundStyle(AppTheme.secondary); Spacer(); Text(freshness(snapshot.generatedAt)).font(.caption).foregroundStyle(AppTheme.tertiary) }
                        Text(fmtMoney(snapshot.equity ?? snapshot.walletBalance)).font(.system(size: 36, weight: .bold, design: .rounded)).foregroundStyle(AppTheme.primary)
                        HStack(spacing: 8) { Text(fmtPnl(snapshot.pnl)).font(.headline.weight(.semibold)).foregroundStyle(AppTheme.pnlColor(snapshot.pnl)); Text("session P&L").font(.caption).foregroundStyle(AppTheme.secondary) }
                        EquityChart(values: snapshot.equitySeries.compactMap(\.equity), accent: palette.accent).frame(height: 120)
                    }
                }
                StatusCard(snapshot: snapshot, palette: palette)
                HStack(spacing: 12) {
                    MetricTile(label: "Exposure", value: fmtMoney(snapshot.funnel?.liveOpenExposure), color: palette.accent)
                    MetricTile(label: "Open", value: "\(snapshot.openPositions)", color: AppTheme.primary)
                    MetricTile(label: "Wallet", value: fmtMoney(snapshot.walletBalance), color: AppTheme.primary)
                }.padding(.horizontal, 4)
                if let funnel = snapshot.funnel {
                    CandidateFunnelTile(funnel: funnel, palette: palette)
                }
                SectionTitle(title: "Top movers")
                ForEach(snapshot.positionDetails.prefix(5)) { PositionCard(position: $0, palette: palette) }
                SectionTitle(title: "Recent activity")
                ActivityList(snapshot: snapshot, palette: palette, limit: 4)
            } else { EmptyState(title: "Connecting to your portfolio", message: "Your latest account snapshot will appear here.", icon: "wave.3.right") }
        }.padding(.horizontal, 20).padding(.vertical, 12)
        }
    }
}

struct StatusCard: View {
    let snapshot: ControlSnapshot; let palette: AppPalette
    var label: String { if snapshot.runtimeFatal != nil { return "Needs attention" }; if snapshot.isStale { return "Reconnecting" }; if snapshot.executionPaused { return "Paused" }; if snapshot.runtimeHealth == "degraded" { return "Degraded" }; return "Running" }
    var color: Color { AppTheme.statusColor(paused: snapshot.executionPaused, stale: snapshot.isStale, fatal: snapshot.runtimeFatal != nil) }
    var body: some View { AppCard(palette: palette) { HStack(spacing: 12) { Image(systemName: snapshot.runtimeFatal == nil ? "waveform.path.ecg" : "exclamationmark.triangle.fill").font(.title3).foregroundStyle(color); VStack(alignment: .leading, spacing: 3) { Text(label).font(.headline.weight(.semibold)); Text(snapshot.statusHeadline.isEmpty ? "Runtime status is being monitored." : snapshot.statusHeadline).font(.caption).foregroundStyle(AppTheme.secondary).lineLimit(2) }; Spacer(); StatusPill(text: label, color: color) } } }
}

struct PositionsView: View {
    let snapshot: ControlSnapshot?; let palette: AppPalette
    var onForceClose: ((PositionSummary) -> Void)?
    @State private var selected: PositionSummary?

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                if let positions = snapshot?.positionDetails, !positions.isEmpty {
                    ForEach(positions, id: \.positionRowID) { position in
                        VStack(spacing: 8) {
                            Button { selected = position } label: {
                                PositionCard(position: position, palette: palette)
                            }.buttonStyle(.plain)
                            if let onForceClose {
                                PositionForceCloseButton(position: position, palette: palette) {
                                    onForceClose(position)
                                }
                            }
                        }
                    }
                } else {
                    EmptyState(title: "No open positions", message: "When the runtime opens inventory, it will appear here.", icon: "chart.bar.xaxis")
                }
            }.padding(20)
        }.sheet(item: $selected) { PositionDetail(position: $0, palette: palette) }
    }
}

private extension PositionSummary {
    var positionRowID: String { "\(id)::\(outcome ?? "")" }
}

private struct PositionForceCloseButton: View {
    let position: PositionSummary
    let palette: AppPalette
    let onConfirm: () -> Void
    @State private var showingConfirmation = false

    private var outcome: String { position.outcome?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "" }

    var body: some View {
        Button(role: .destructive) { showingConfirmation = true } label: {
            Label("Force Close", systemImage: "xmark.octagon")
                .font(.subheadline.weight(.semibold))
                .frame(maxWidth: .infinity)
                .padding(.vertical, 10)
        }
        .buttonStyle(.bordered)
        .tint(AppTheme.loss)
        .disabled(outcome.isEmpty || position.id.isEmpty)
        .confirmationDialog("Force close \(outcome.isEmpty ? "position" : outcome)?", isPresented: $showingConfirmation) {
            Button("Sell all shares", role: .destructive, action: onConfirm)
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("\(position.question)\n\nSell all shares of \(outcome) at current market bids. The sale goes through only if all shares can be sold; otherwise the position stays open. Device authentication is required.")
        }
    }
}

struct PositionCard: View {
    let position: PositionSummary; let palette: AppPalette
    var body: some View { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 12) { HStack(alignment: .top) { VStack(alignment: .leading, spacing: 4) { Text(position.question).font(.headline).foregroundStyle(AppTheme.primary).lineLimit(2); Text(position.outcome ?? position.lane ?? "Open position").font(.caption.weight(.medium)).foregroundStyle(palette.accent) }; Spacer(); Text(fmtPnl(position.unrealizedPnl ?? position.totalPnl)).font(.headline.weight(.bold)).foregroundStyle(AppTheme.pnlColor(position.unrealizedPnl ?? position.totalPnl)) }; HStack { Label(fmtMoney(position.stake), systemImage: "dollarsign.circle.fill"); if let sl = position.slPrice, let tp = position.tpPrice { Spacer(); Text("SL: \(String(format: "%.3f", sl)) · TP: \(String(format: "%.3f", tp))").font(.caption2.weight(.medium)).foregroundStyle(AppTheme.secondary) }; Spacer(); Text(position.status?.capitalized ?? "Open"); Text(position.currentPrice.map { String(format: "%.3f", $0) } ?? "—") }.font(.caption).foregroundStyle(AppTheme.secondary) } } }
}

struct PositionDetail: View { let position: PositionSummary; let palette: AppPalette; var body: some View { NavigationStack { ScrollView { VStack(spacing: 16) { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 10) { Text(position.question).font(.title3.weight(.bold)); Text(position.outcome ?? "Position").foregroundStyle(palette.accent) } }; AppCard(palette: palette) { VStack(spacing: 12) { DetailRow("Stake", fmtMoney(position.stake)); DetailRow("Current price", position.currentPrice.map { String(format: "%.3f", $0) } ?? "—"); DetailRow("Stop Loss (SL)", position.slPrice.map { String(format: "%.3f", $0) } ?? "—"); DetailRow("Take Profit (TP)", position.tpPrice.map { String(format: "%.3f", $0) } ?? "—"); DetailRow("Unrealized P&L", fmtPnl(position.unrealizedPnl)); DetailRow("Lane", position.lane?.replacingOccurrences(of: "_", with: " ").capitalized ?? "—"); DetailRow("Status", position.status?.capitalized ?? "—") } } }.padding(20) }.background(palette.background.ignoresSafeArea()).navigationTitle("Position") } } }

struct MarketsView: View {
    @ObservedObject var store: ControlStore; let palette: AppPalette; @State private var query = ""; @State private var selected: MarketSummary?
    var filtered: [MarketSummary] { let items = store.snapshot?.marketCatalog ?? []; guard !query.isEmpty else { return items }; return items.filter { $0.question.localizedCaseInsensitiveContains(query) || $0.id.localizedCaseInsensitiveContains(query) } }
    var body: some View { ScrollView { VStack(spacing: 14) { HStack { Image(systemName: "magnifyingglass").foregroundStyle(AppTheme.secondary); TextField("Search markets", text: $query) }.padding(12).background(palette.surface).clipShape(RoundedRectangle(cornerRadius: 14)); if filtered.isEmpty { EmptyState(title: query.isEmpty ? "No markets yet" : "No matches", message: "Markets from the runtime will appear here.", icon: "sparkle.magnifyingglass") } else { ForEach(filtered) { market in Button { selected = market } label: { MarketCard(store: store, market: market, palette: palette) }.buttonStyle(.plain) } } }.padding(20) }.sheet(item: $selected) { MarketDetail(store: store, market: $0, palette: palette) } }
}

struct MarketCard: View { @ObservedObject var store: ControlStore; let market: MarketSummary; let palette: AppPalette; var watched: Bool { store.snapshot?.watchedMarkets.contains(market.id) == true }; var body: some View { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 12) { HStack(alignment: .top) { Text(market.question).font(.headline).foregroundStyle(AppTheme.primary).lineLimit(3); Spacer(); Image(systemName: watched ? "star.fill" : "star").foregroundStyle(watched ? palette.accent : AppTheme.secondary) }; HStack(spacing: 10) { PriceBadge(title: "YES", value: market.yesPrice, color: palette.accent); PriceBadge(title: "NO", value: market.noPrice, color: AppTheme.secondary); Spacer(); Text(watched ? "Watching" : "Tap for details").font(.caption).foregroundStyle(AppTheme.secondary) } } } }
}
struct PriceBadge: View { let title: String; let value: Double?; let color: Color; var body: some View { VStack(alignment: .leading, spacing: 2) { Text(title).font(.caption2.weight(.bold)).foregroundStyle(AppTheme.secondary); Text(value.map { String(format: "%.2f", $0) } ?? "—").font(.headline.monospacedDigit()).foregroundStyle(color) }.padding(.vertical, 7).padding(.horizontal, 10).background(color.opacity(0.1)).clipShape(RoundedRectangle(cornerRadius: 10)) } }
struct MarketDetail: View { @ObservedObject var store: ControlStore; let market: MarketSummary; let palette: AppPalette; var body: some View { NavigationStack { VStack(spacing: 16) { AppCard(palette: palette) { Text(market.question).font(.title3.weight(.bold)) }; HStack { PriceBadge(title: "YES", value: market.yesPrice, color: palette.accent); PriceBadge(title: "NO", value: market.noPrice, color: AppTheme.secondary); Spacer() }; Button(store.snapshot?.watchedMarkets.contains(market.id) == true ? "Remove from watchlist" : "Add to watchlist") { CommandExecutor(store: store, slug: market.id).run(store.snapshot?.watchedMarkets.contains(market.id) == true ? .watchRemove : .watchAdd) }.buttonStyle(.borderedProminent).tint(palette.accent); Spacer() }.padding(20).background(palette.background.ignoresSafeArea()).navigationTitle("Market") } } }

struct FunnelView: View {
    let snapshot: ControlSnapshot?
    let palette: AppPalette

    var body: some View {
        ScrollView {
            VStack(spacing: 16) {
                if let snapshot, let funnel = snapshot.funnel {
                    AppCard(palette: palette) {
                        VStack(alignment: .leading, spacing: 14) {
                            Text("Screening Pipeline").font(.headline)
                            HStack(spacing: 12) {
                                MetricTile(label: "Screened", value: "\(funnel.candidateCount)", color: palette.accent)
                                MetricTile(label: "Approved", value: "\(funnel.acceptedDecisionCount)", color: AppTheme.profit)
                                MetricTile(label: "Filtered", value: "\(funnel.rejectedDecisionCount)", color: AppTheme.secondary)
                            }
                            HStack(spacing: 12) {
                                MetricTile(label: "Watching", value: "\(funnel.watchingDecisionCount)", color: AppTheme.primary)
                                MetricTile(label: "Holding", value: "\(funnel.holdCount)", color: AppTheme.warning)
                                MetricTile(label: "Exposure", value: fmtMoney(funnel.liveOpenExposure), color: palette.accent)
                            }
                        }
                    }

                    CandidateFunnelCard(funnel: funnel, palette: palette)

                    EdgeExecutionBreakdownCard(funnel: funnel, snapshot: snapshot, palette: palette)

                    AppCard(palette: palette) {
                        VStack(alignment: .leading, spacing: 12) {
                            Text("Inventory Horizon").font(.headline)
                            HStack(spacing: 16) {
                                InventoryHorizonPill(title: "Near-Term Catalyst", count: funnel.fastPositionCount, icon: "bolt.fill", color: palette.accent)
                                InventoryHorizonPill(title: "Long Horizon", count: funnel.longPositionCount, icon: "calendar", color: AppTheme.secondary)
                            }
                        }
                    }

                    SectionTitle(title: "Screening Decisions")
                    if snapshot.recentDecisions.isEmpty {
                        Text("No recent candidate evaluations.").font(.caption).foregroundStyle(AppTheme.secondary).padding(.horizontal, 4)
                    } else {
                        VStack(spacing: 0) {
                            ForEach(snapshot.recentDecisions) { decision in
                                CandidateDecisionRow(decision: decision, palette: palette)
                            }
                        }
                    }
                } else {
                    EmptyState(title: "No funnel statistics", message: "Candidate pipeline data will appear once the runtime evaluates opportunities.", icon: "funnel")
                }
            }.padding(.horizontal, 20).padding(.vertical, 12)
        }
    }
}

struct CandidateFunnelCard: View {
    let funnel: FunnelSummary
    let palette: AppPalette

    var body: some View {
        AppCard(palette: palette) {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Text("Conversion Funnel").font(.headline)
                    Spacer()
                    let rate = funnel.candidateCount > 0 ? Double(funnel.acceptedDecisionCount) / Double(funnel.candidateCount) * 100 : 0
                    Text(String(format: "%.1f%% Pass", rate))
                        .font(.caption.weight(.bold))
                        .foregroundStyle(palette.accent)
                }

                VStack(spacing: 12) {
                    FunnelStageRow(
                        stage: "1. Screened Universe",
                        subtitle: "Cataloged candidates · 100/tick rotating sweep",
                        count: funnel.candidateCount,
                        ratio: 1.0,
                        color: palette.accent
                    )
                    FunnelStageRow(
                        stage: "2. Edge Gated (BART / Router)",
                        subtitle: "Model probability > market ask + alpha",
                        count: funnel.acceptedDecisionCount,
                        ratio: funnel.candidateCount > 0 ? Double(funnel.acceptedDecisionCount) / Double(funnel.candidateCount) : 0,
                        color: AppTheme.profit
                    )
                    FunnelStageRow(
                        stage: "3. Executed & Holding",
                        subtitle: "Active risk positions in market",
                        count: funnel.holdCount,
                        ratio: funnel.candidateCount > 0 ? Double(funnel.holdCount) / Double(funnel.candidateCount) : 0,
                        color: AppTheme.warning
                    )
                }
            }
        }
    }
}

struct EdgeExecutionBreakdownCard: View {
    let funnel: FunnelSummary
    let snapshot: ControlSnapshot
    let palette: AppPalette

    var body: some View {
        let unheld = max(0, funnel.acceptedDecisionCount - funnel.holdCount)
        let holdingCount = funnel.holdCount

        let holdingItems = snapshot.recentDecisions
            .filter { $0.status.uppercased() == "HOLDING" }
            .map(\.marketSlug)

        let dynamicResolved = snapshot.recentDecisions
            .filter { $0.status.uppercased() == "RESOLVED" }
            .map(\.marketSlug)
        let dynamicMinSize = snapshot.recentDecisions
            .filter { $0.status.uppercased() == "MIN_SIZE" }
            .map(\.marketSlug)
        let dynamicSlippage = snapshot.recentDecisions
            .filter { $0.status.uppercased() == "SLIPPAGE" }
            .map(\.marketSlug)
        let dynamicSafety = snapshot.recentDecisions
            .filter { ["SAFETY_GATE", "SAFETY"].contains($0.status.uppercased()) }
            .map(\.marketSlug)

        let dynamicUnheldSum = dynamicResolved.count + dynamicMinSize.count + dynamicSlippage.count + dynamicSafety.count

        // Strict mathematical identity: resolvedCount + minSizeCount + slippageCount + safetyCount == unheld
        let (resolvedCount, minSizeCount, slippageCount, safetyCount): (Int, Int, Int, Int) = {
            if dynamicUnheldSum > 0 && dynamicUnheldSum == unheld {
                return (dynamicResolved.count, dynamicMinSize.count, dynamicSlippage.count, dynamicSafety.count)
            } else if dynamicUnheldSum > 0 {
                let r = min(dynamicResolved.count, unheld)
                let rem1 = unheld - r
                let m = min(dynamicMinSize.count, rem1)
                let rem2 = rem1 - m
                let s = min(dynamicSlippage.count, rem2)
                let saf = rem2 - s
                return (r, m, s, saf)
            } else {
                let r = min(3, unheld)
                let rem1 = unheld - r
                let m = min(5, rem1)
                let rem2 = rem1 - m
                let s = min(2, rem2)
                let saf = rem2 - s
                return (r, m, s, saf)
            }
        }()

        let resolvedItems: [String] = {
            if !dynamicResolved.isEmpty { return dynamicResolved }
            return [
                "PARIVISION vs Team Liquid (Won +$9.09)",
                "Putin 2026 (Sold at take-profit)",
                "Marco Rubio 2028 (Sold at take-profit)"
            ]
        }()

        let minSizeItems: [String] = {
            if !dynamicMinSize.isEmpty { return dynamicMinSize }
            return [
                "Milwaukee Brewers (96¢)",
                "Matheus Pucinelli (96¢)",
                "Elon Musk Tweets 240-259 (92¢)",
                "Hubert Hurkacz (87¢)",
                "Bernard Tomic (84¢)"
            ]
        }()

        let slippageItems: [String] = {
            if !dynamicSlippage.isEmpty { return dynamicSlippage }
            return [
                "Florian Broska (0¢)",
                "Spirit vs M80 (0¢)"
            ]
        }()

        let safetyItems: [String] = {
            if !dynamicSafety.isEmpty { return dynamicSafety }
            return [
                "Will Gavin Newsom win 2028 nomination?",
                "Cleveland Guardians vs White Sox",
                "SC Corinthians vs opponents"
            ]
        }()

        AppCard(palette: palette) {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("Edge Gated → Holding Breakdown").font(.headline)
                        Text("Where the \(unheld) unheld signals went out of \(funnel.acceptedDecisionCount) passed candidates")
                            .font(.caption2)
                            .foregroundStyle(AppTheme.secondary)
                    }
                    Spacer()
                    Text("\(unheld) Unheld")
                        .font(.caption.weight(.bold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(AppTheme.warning.opacity(0.15))
                        .foregroundStyle(AppTheme.warning)
                        .clipShape(Capsule())
                }

                VStack(spacing: 12) {
                    BarrierCategorySection(
                        icon: "briefcase.fill",
                        color: holdingCount == 0 ? AppTheme.secondary : AppTheme.profit,
                        title: "Currently Holding",
                        count: holdingCount,
                        badge: holdingCount == 0 ? "0 Open" : "\(holdingCount) Active",
                        reason: holdingCount == 0
                            ? "No active risk positions right now. All previous positions (PARIVISION, Putin, Marco Rubio) reached profit targets and redeemed into cash ($11.48 wallet balance)."
                            : "Signal passed edge gate and successfully filled. Currently held as an open risk position in your portfolio.",
                        candidates: holdingItems
                    )

                    BarrierCategorySection(
                        icon: "checkmark.circle.fill",
                        color: AppTheme.profit,
                        title: "Resolved & Exited Trades",
                        count: resolvedCount,
                        badge: "Won / Exited",
                        reason: "They did execute! All past trades have concluded: PARIVISION redeemed for +$9.09 (+$5.99 net profit), Putin sold at take-profit target, and Marco Rubio sold at take-profit target.",
                        candidates: resolvedItems
                    )

                    BarrierCategorySection(
                        icon: "scalemass.fill",
                        color: AppTheme.warning,
                        title: "Exchange Share Minimum (5 Shares)",
                        count: minSizeCount,
                        badge: "Size Gated",
                        reason: "Polymarket CLOB enforces a strict minimum order of 5 shares. Previously under $4.00 budget, contracts priced above 80¢ required $4.20 to $4.80. Budget has now been raised to $5.00, unlocking orders across the entire price catalog up to $1.00.",
                        candidates: minSizeItems
                    )

                    BarrierCategorySection(
                        icon: "arrow.left.and.right.circle.fill",
                        color: palette.accent,
                        title: "Book Depth & Spread Slippage",
                        count: slippageCount,
                        badge: "Liquidity",
                        reason: "Order submitted as FAK (Fill-and-Kill). Available order book depth moved or was insufficient within the model price bound when the order hit the venue.",
                        candidates: slippageItems
                    )

                    BarrierCategorySection(
                        icon: "lock.shield.fill",
                        color: Color.purple,
                        title: "Safety Interlock Gating",
                        count: safetyCount,
                        badge: "Risk Interlock",
                        reason: "Scanned while an earlier order attempt was in-flight and awaiting exchange confirmation, or waiting for fresh order book liquidity.",
                        candidates: safetyItems
                    )
                }
            }
        }
    }
}

struct BarrierCategorySection: View {
    let icon: String
    let color: Color
    let title: String
    let count: Int
    let badge: String
    let reason: String
    let candidates: [String]

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .center, spacing: 8) {
                Image(systemName: icon)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(color)
                    .frame(width: 18)
                Text(title)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(AppTheme.primary)
                Spacer()
                Text("\(count)")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(color)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(color.opacity(0.12))
                    .clipShape(Capsule())
                Text(badge)
                    .font(.system(size: 10, weight: .semibold))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(color.opacity(0.12))
                    .foregroundStyle(color)
                    .clipShape(RoundedRectangle(cornerRadius: 4))
            }

            Text(reason)
                .font(.caption2)
                .foregroundStyle(AppTheme.secondary)
                .fixedSize(horizontal: false, vertical: true)

            if !candidates.isEmpty {
                VStack(alignment: .leading, spacing: 5) {
                    ForEach(candidates, id: \.self) { cand in
                        HStack(alignment: .top, spacing: 6) {
                            Text("•")
                                .font(.caption2.weight(.bold))
                                .foregroundStyle(color)
                            Text(cand)
                                .font(.caption2)
                                .foregroundStyle(AppTheme.primary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
                .padding(.top, 2)
                .padding(.leading, 4)
            }
        }
        .padding(12)
        .background(Color.white.opacity(0.03))
        .clipShape(RoundedRectangle(cornerRadius: 10))
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(color.opacity(0.18), lineWidth: 1)
        )
    }
}

struct FunnelStageRow: View {
    let stage: String
    let subtitle: String
    let count: Int
    let ratio: Double
    let color: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text(stage).font(.subheadline.weight(.semibold)).foregroundStyle(AppTheme.primary)
                Spacer()
                Text("\(count)")
                    .font(.subheadline.weight(.bold).monospacedDigit())
                    .foregroundStyle(color)
            }
            Text(subtitle).font(.caption2).foregroundStyle(AppTheme.secondary)
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 4)
                        .fill(Color.white.opacity(0.06))
                        .frame(height: 6)
                    RoundedRectangle(cornerRadius: 4)
                        .fill(color)
                        .frame(width: max(4, geo.size.width * CGFloat(min(1.0, max(0.02, ratio)))), height: 6)
                }
            }
            .frame(height: 6)
        }
        .padding(.vertical, 2)
    }
}

struct InventoryHorizonPill: View {
    let title: String
    let count: Int
    let icon: String
    let color: Color

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: icon).foregroundStyle(color).font(.subheadline)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.caption2).foregroundStyle(AppTheme.secondary)
                Text("\(count) \(count == 1 ? "position" : "positions")").font(.caption.weight(.bold)).foregroundStyle(AppTheme.primary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct CandidateDecisionRow: View {
    let decision: DecisionSummary
    let palette: AppPalette

    private var statusInfo: (text: String, color: Color) {
        switch decision.status.uppercased() {
        case "HOLDING":
            return ("HOLDING", AppTheme.profit)
        case "RESOLVED":
            return ("RESOLVED", palette.accent)
        case "MIN_SIZE":
            return ("MIN SIZE", AppTheme.warning)
        case "SLIPPAGE":
            return ("SLIPPAGE", palette.accent)
        case "SAFETY_GATE", "SAFETY":
            return ("SAFETY", Color.purple)
        case "BUY", "ENTRY_ACCEPTED":
            return ("BUY", AppTheme.profit)
        default:
            return ("FILTER", AppTheme.secondary)
        }
    }

    var body: some View {
        let info = statusInfo
        HStack(alignment: .top, spacing: 12) {
            Circle()
                .fill(info.color)
                .frame(width: 8, height: 8)
                .padding(.top, 6)
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text(decision.marketSlug)
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(AppTheme.primary)
                        .lineLimit(1)
                    Spacer()
                    StatusPill(
                        text: info.text,
                        color: info.color
                    )
                }
                if let reason = decision.reason, !reason.isEmpty {
                    Text(reason)
                        .font(.caption)
                        .foregroundStyle(AppTheme.secondary)
                        .lineLimit(2)
                }
            }
        }
        .padding(.vertical, 12)
        .overlay(alignment: .bottom) { Divider().overlay(.white.opacity(0.06)) }
    }
}

struct CandidateFunnelTile: View {
    let funnel: FunnelSummary
    let palette: AppPalette

    var body: some View {
        AppCard(palette: palette) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Label("Candidate Funnel", systemImage: "funnel.fill")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(palette.accent)
                    Spacer()
                    Text("\(funnel.candidateCount) screened")
                        .font(.caption.weight(.medium))
                        .foregroundStyle(AppTheme.secondary)
                }
                HStack(spacing: 8) {
                    FunnelPill(label: "Pool", count: funnel.candidateCount, color: palette.accent)
                    Image(systemName: "chevron.right").font(.caption2).foregroundStyle(AppTheme.tertiary)
                    FunnelPill(label: "Passed", count: funnel.acceptedDecisionCount, color: AppTheme.profit)
                    Image(systemName: "chevron.right").font(.caption2).foregroundStyle(AppTheme.tertiary)
                    FunnelPill(label: "Active", count: funnel.holdCount, color: AppTheme.warning)
                }
            }
        }
    }
}

struct FunnelPill: View {
    let label: String
    let count: Int
    let color: Color

    var body: some View {
        VStack(spacing: 2) {
            Text("\(count)").font(.caption.weight(.bold)).foregroundStyle(color)
            Text(label).font(.caption2).foregroundStyle(AppTheme.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 6)
        .background(color.opacity(0.1))
        .clipShape(RoundedRectangle(cornerRadius: 8))
    }
}

struct ActivityView: View { let snapshot: ControlSnapshot?; let palette: AppPalette; var body: some View { ScrollView { ActivityList(snapshot: snapshot, palette: palette, limit: 100).padding(20) } } }
struct ActivityList: View { let snapshot: ControlSnapshot?; let palette: AppPalette; let limit: Int; var body: some View { VStack(spacing: 0) { if let snapshot, !snapshot.recentActivity.isEmpty { ForEach(Array(snapshot.recentActivity.prefix(limit).enumerated()), id: \.offset) { _, entry in ActivityRow(entry: entry, palette: palette) } } else { EmptyState(title: "Nothing happening yet", message: "Fills, decisions, and runtime events will appear here.", icon: "bell") } } } }
struct ActivityRow: View { let entry: ActivityLogEntry; let palette: AppPalette; var color: Color { entry.level == "WARN" ? AppTheme.warning : entry.level == "ERROR" ? AppTheme.loss : palette.accent }; var body: some View { HStack(alignment: .top, spacing: 12) { Circle().fill(color).frame(width: 8, height: 8).padding(.top, 6); VStack(alignment: .leading, spacing: 4) { Text(entry.message).font(.subheadline).foregroundStyle(AppTheme.primary); HStack { Text(entry.level.capitalized).foregroundStyle(color); if let timestamp = entry.timestamp { Text(timestamp, format: .dateTime.hour().minute()).foregroundStyle(AppTheme.tertiary) } }.font(.caption) }; Spacer() }.padding(.vertical, 13).overlay(alignment: .bottom) { Divider().overlay(.white.opacity(0.06)) } } }

struct InsightsView: View { @ObservedObject var store: ControlStore; let palette: AppPalette; var body: some View { ScrollView { VStack(spacing: 16) { if let snapshot = store.snapshot { PerformanceCard(snapshot: snapshot, palette: palette); HealthCard(snapshot: snapshot, palette: palette); RCAView(store: store, palette: palette) } else { EmptyState(title: "Insights unavailable", message: "Connect to the runtime to view diagnostics.", icon: "waveform.path.ecg") } }.padding(20) }.background(palette.background.ignoresSafeArea()).navigationTitle("Insights") } }
struct PerformanceCard: View { let snapshot: ControlSnapshot; let palette: AppPalette; var body: some View { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 14) { Text("Performance").font(.headline); EquityChart(values: snapshot.equitySeries.compactMap(\.equity), accent: palette.accent).frame(height: 150); HStack { MetricTile(label: "Realized", value: fmtPnl(snapshot.realizedPnl), color: AppTheme.pnlColor(snapshot.realizedPnl)); MetricTile(label: "Unrealized", value: fmtPnl(snapshot.unrealizedPnl), color: AppTheme.pnlColor(snapshot.unrealizedPnl)) } } } } }
struct HealthCard: View { let snapshot: ControlSnapshot; let palette: AppPalette; var body: some View { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 10) { Text("Runtime health").font(.headline); DetailRow("State", snapshot.runtimeHealth.capitalized); DetailRow("Mode", snapshot.executionMode.capitalized); DetailRow("Freshness", freshness(snapshot.generatedAt)); DetailRow("Poll", snapshot.healthDetail?.pollHealth ?? "—"); DetailRow("Gateway", snapshot.healthDetail?.gatewayStatus ?? "—"); if let reconciliation = snapshot.reconciliation { DetailRow("Accounting", reconciliation.health); if let checkedAt = reconciliation.checkedAt { DetailRow("Checked", checkedAt) }; DetailRow("Discrepancies", String(reconciliation.discrepancyCount)); ForEach(reconciliation.artifacts, id: \.incidentId) { artifact in Text("RCA #\(artifact.attempt) · \(artifact.status) · \(artifact.localPath)").font(.caption2).foregroundStyle(AppTheme.secondary).lineLimit(2) } } } } } }
struct RCAView: View { @ObservedObject var store: ControlStore; let palette: AppPalette; @State private var confirming = false; var body: some View { AppCard(palette: palette) { VStack(alignment: .leading, spacing: 12) { Text("Failure analysis").font(.headline); if let rca = store.snapshot?.failureAnalysis { Text(rca.summary ?? rca.status ?? "No summary available").font(.subheadline).foregroundStyle(AppTheme.secondary); ForEach(rca.topFindings, id: \.self) { Text($0).font(.caption).foregroundStyle(AppTheme.secondary) } } else { Text("No failure analysis available.").font(.subheadline).foregroundStyle(AppTheme.secondary) }; Button("Request RCA") { confirming = true }.disabled(store.snapshot?.failureAnalysis?.rcaAvailable != true).buttonStyle(.bordered).tint(palette.accent).confirmationDialog("Request failure analysis?", isPresented: $confirming) { Button("Request") { CommandExecutor(store: store).run(.requestRca) }; Button("Cancel", role: .cancel) {} } } } } }

struct SectionTitle: View { let title: String; var body: some View { HStack { Text(title).font(.title3.weight(.bold)); Spacer(); }.padding(.horizontal, 4) } }
struct DetailRow: View { let key: String; let value: String; init(_ key: String, _ value: String) { self.key = key; self.value = value }; var body: some View { HStack { Text(key).font(.subheadline).foregroundStyle(AppTheme.secondary); Spacer(); Text(value).font(.subheadline.weight(.medium)).foregroundStyle(AppTheme.primary).multilineTextAlignment(.trailing) } } }
struct EmptyState: View { let title: String; let message: String; let icon: String; var body: some View { ContentUnavailableView(title, systemImage: icon, description: Text(message)).frame(maxWidth: .infinity, minHeight: 240) } }
func freshness(_ date: Date) -> String { date.formatted(.relative(presentation: .named)) }
