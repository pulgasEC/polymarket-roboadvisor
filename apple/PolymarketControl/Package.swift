// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "PolymarketControl",
    platforms: [.macOS(.v14), .iOS(.v17)],
    products: [.library(name: "ControlPlane", targets: ["ControlPlane"])],
    targets: [
        .target(name: "ControlPlane", path: "Sources/ControlPlane"),
        .testTarget(name: "ControlPlaneTests", dependencies: ["ControlPlane"], path: "Tests/ControlPlaneTests"),
    ]
)
