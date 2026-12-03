import Foundation

/// Serializes a latest-value async side effect.
///
/// CloudKit can deliver several notifications for one snapshot while an
/// ActivityKit update is still pending. Keeping one worker and only its newest
/// pending state prevents those notifications from creating an unbounded task
/// queue.
@MainActor
final class CoalescingStateUpdater<State: Equatable> {
    typealias Operation = @MainActor (State) async -> Bool

    private let operation: Operation
    private var lastDelivered: State?
    private var pending: State?
    private var worker: Task<Void, Never>?

    init(operation: @escaping Operation) {
        self.operation = operation
    }

    func submit(_ state: State) {
        guard state != lastDelivered, state != pending else { return }

        guard worker != nil else {
            worker = Task { [weak self] in
                await self?.drain(startingWith: state)
            }
            return
        }
        pending = state
    }

    private func drain(startingWith initial: State) async {
        var next: State? = initial
        while let state = next {
            if await operation(state) {
                lastDelivered = state
            }

            if let newest = pending, newest != lastDelivered {
                pending = nil
                next = newest
            } else {
                pending = nil
                next = nil
            }
        }
        worker = nil
    }
}

#if os(iOS)
import ActivityKit

struct TerminalActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var paused: Bool
        var sessionPnl: Double
        var openPositions: Int
        var health: String
    }
    var name: String = "Polymarket Control"
}

@MainActor
enum TerminalLiveActivityManager {
    private static var updater: CoalescingStateUpdater<TerminalActivityAttributes.ContentState>?

    private static func deliver(_ state: TerminalActivityAttributes.ContentState) async -> Bool {
        if Activity<TerminalActivityAttributes>.activities.isEmpty {
            return (try? Activity.request(
                attributes: TerminalActivityAttributes(),
                content: .init(state: state, staleDate: nil),
                pushType: nil
            )) != nil
        }

        for activity in Activity<TerminalActivityAttributes>.activities {
            await activity.update(.init(state: state, staleDate: nil))
        }
        return true
    }

    static func update(from snapshot: ControlSnapshot) {
        guard ActivityAuthorizationInfo().areActivitiesEnabled else { return }
        let state = TerminalActivityAttributes.ContentState(
            paused: snapshot.executionPaused,
            sessionPnl: snapshot.pnl,
            openPositions: snapshot.openPositions,
            health: snapshot.runtimeHealth
        )
        let currentUpdater: CoalescingStateUpdater<TerminalActivityAttributes.ContentState>
        if let updater {
            currentUpdater = updater
        } else {
            let created = CoalescingStateUpdater(operation: deliver)
            updater = created
            currentUpdater = created
        }
        currentUpdater.submit(state)
    }
}
#endif
