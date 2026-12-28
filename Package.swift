// swift-tools-version: 5.9

import PackageDescription

let package = Package(
    name: "CodexAgent",
    platforms: [.iOS(.v15)],
    products: [
        .library(name: "CodexAgent", targets: ["CodexAgent"]),
        .library(
            name: "CodexAgentAuthentication",
            targets: ["CodexAgentAuthentication"]
        ),
        .library(
            name: "CodexAgentObservation",
            targets: ["CodexAgentObservation"]
        ),
        .library(
            name: "CodexAgentSwiftSupport",
            targets: ["CodexAgentSwiftSupport"]
        ),
    ],
    targets: [
        .binaryTarget(
            name: "CodexAgent",
            url: "https://github.com/codex-agent-labs/codex-agent/releases/download/sdk%2Fv0.8.0/CodexAgent-0.8.0.xcframework.zip",
            checksum: "4918b9a89c7286c82b1aef2307209ae5f8139ac5c2d9a8766d53381e04e87831"
        ),
        .target(
            name: "CodexAgentAuthentication",
            dependencies: ["CodexAgent"],
            path: "codex-agent-runtime-ios/apple/Sources/CodexAgentAuthentication",
            resources: [.copy("PrivacyInfo.xcprivacy")]
        ),
        .target(
            name: "CodexAgentObservation",
            dependencies: ["CodexAgent"],
            path: "codex-agent-runtime-ios/apple/Sources/CodexAgentObservation"
        ),
        .target(
            name: "CodexAgentSwiftSupport",
            dependencies: ["CodexAgent"],
            path: "codex-agent-runtime-ios/apple/Sources/CodexAgentSwiftSupport"
        ),
    ]
)
