import Foundation

/// Fail-closed guardrails for the Mac relay → iPhone CloudKit payload contract.
/// See `docs/cloudkit-control-contract.md` and `CloudKitControlContractTests`.
public enum CloudKitContractViolation: Error, LocalizedError, Equatable {
    case payloadRoundTripFailed(String)
    case readBackMissing
    case readBackMismatch(generatedAt: Date, readBackGeneratedAt: Date)

    public var errorDescription: String? {
        switch self {
        case .payloadRoundTripFailed(let detail):
            return "CloudKit payload failed encode/decode roundtrip: \(detail)"
        case .readBackMissing:
            return "CloudKit read-back returned no ControlSnapshot immediately after publish"
        case .readBackMismatch(let expected, let actual):
            return "CloudKit read-back generatedAt mismatch: expected \(expected), got \(actual)"
        }
    }
}

public enum CloudKitSnapshotContract {
    // ISO-8601 JSON intentionally has lower precision than Date's internal
    // representation. Compare transport timestamps at one-second precision,
    // while still rejecting a genuinely different snapshot.
    private static func sameTimestamp(_ lhs: Date, _ rhs: Date) -> Bool {
        abs(lhs.timeIntervalSince1970 - rhs.timeIntervalSince1970) < 1.0
    }

    /// Every publish must survive this before touching CloudKit.
    public static func verifyPayloadRoundTrip(_ snapshot: ControlSnapshot) throws {
        do {
            let encoded = try ControlSnapshotPayload.encode(snapshot)
            guard let decoded = try ControlSnapshotPayload.decode(encoded) else {
                throw CloudKitContractViolation.payloadRoundTripFailed("decode returned nil")
            }
            guard sameTimestamp(decoded.generatedAt, snapshot.generatedAt) else {
                throw CloudKitContractViolation.payloadRoundTripFailed("generatedAt changed during roundtrip")
            }
            guard decoded.recentActivity.count == snapshot.recentActivity.count else {
                throw CloudKitContractViolation.payloadRoundTripFailed("recentActivity count changed during roundtrip")
            }
            guard decoded.equitySeries.count == snapshot.equitySeries.count else {
                throw CloudKitContractViolation.payloadRoundTripFailed("equitySeries count changed during roundtrip")
            }
        } catch let violation as CloudKitContractViolation {
            throw violation
        } catch {
            throw CloudKitContractViolation.payloadRoundTripFailed(error.localizedDescription)
        }
    }

    /// Transport must return the record the phone will fetch.
    public static func verifyTransportReadBack(published: ControlSnapshot, readBack: ControlSnapshot?) throws {
        guard let readBack else { throw CloudKitContractViolation.readBackMissing }
        guard sameTimestamp(readBack.generatedAt, published.generatedAt) else {
            throw CloudKitContractViolation.readBackMismatch(
                generatedAt: published.generatedAt,
                readBackGeneratedAt: readBack.generatedAt
            )
        }
    }
}
