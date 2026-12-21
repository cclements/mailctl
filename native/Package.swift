// swift-tools-version: 6.0

import PackageDescription

let package = Package(
    name: "MailCTL",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .executable(name: "MailCTLCapabilityHost", targets: ["MailCTLCapabilityHost"]),
    ],
    targets: [
        // Mail's scripting vocabulary, generated from Mail.app's own
        // dictionary, plus one Objective-C call Swift cannot make. The host
        // sends Apple Events to Mail itself, in process: see MailBridge.swift
        // for why that matters and why nothing here runs osascript.
        .target(
            name: "MailScripting",
            linkerSettings: [
                .linkedFramework("ScriptingBridge"),
            ]
        ),
        .executableTarget(
            name: "MailCTLCapabilityHost",
            dependencies: ["MailScripting"],
            exclude: ["Info.plist"],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ScriptingBridge"),
            ]
        ),
        // The host's decisions that need no Mail: what a failed change may
        // say about its outcome. `swift test --package-path native` runs them.
        .testTarget(
            name: "MailCTLCapabilityHostTests",
            dependencies: ["MailCTLCapabilityHost"]
        ),
    ]
)
