// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "XiryuTesting",
    platforms: [.macOS(.v13)],
    products: [
        .library(name: "XiryuTesting", targets: ["XiryuTesting"]),
        .executable(name: "PaymentDriver", targets: ["PaymentDriver"])
    ],
    targets: [
        .target(name: "XiryuTesting"),
        .executableTarget(name: "PaymentDriver", dependencies: ["XiryuTesting"]),
        .testTarget(name: "PaymentTests", dependencies: ["XiryuTesting"]),
        .testTarget(name: "XiryuTestingTests", dependencies: ["XiryuTesting"])
    ]
)
