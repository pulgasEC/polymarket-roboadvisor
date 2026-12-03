import Foundation
import UserNotifications

public protocol NotificationScheduling: Sendable {
    func notify(title: String, body: String) async
    func requestAuthorization() async
}

public struct ImportantNotificationScheduler: NotificationScheduling {
    public init() {}
    public func requestAuthorization() async {
        _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge])
    }
    public func notify(title: String, body: String) async {
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        try? await UNUserNotificationCenter.current().add(request)
    }
}

#if os(iOS)
import UIKit

public final class ControlAppDelegate: NSObject, UIApplicationDelegate {
    public func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        Task(priority: .background) {
            await ImportantNotificationScheduler().requestAuthorization()
        }
        return true
    }
    public func application(_ application: UIApplication, didReceiveRemoteNotification userInfo: [AnyHashable: Any], fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void) {
        NotificationCenter.default.post(name: .controlSnapshotPushReceived, object: nil)
        completionHandler(.newData)
    }
}

extension Notification.Name {
    static let controlSnapshotPushReceived = Notification.Name("controlSnapshotPushReceived")
}
#endif
