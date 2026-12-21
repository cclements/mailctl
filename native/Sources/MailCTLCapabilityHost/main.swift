import AppKit
import Foundation

if CommandLine.arguments.dropFirst() == ["--install-python-runtime"] {
    do {
        guard let host = verifiedRunningHost() else {
            throw NSError(domain: "MailCTL", code: 65, userInfo: [NSLocalizedDescriptionKey: "App signature verification failed."])
        }
        try installPackagedPython(host: host)
        exit(0)
    } catch {
        FileHandle.standardError.write(Data("Python installation failed: \(error.localizedDescription)\n".utf8))
        exit(Int32((error as NSError).code == 77 ? 77 : 1))
    }
}

// Only the LaunchAgent serves. Opened any other way (a double-click in Finder),
// a second copy would take the socket from the one launchd keeps alive and
// leave it deaf. Say so and leave.
guard CommandLine.arguments.contains("--run-capability-host") else {
    let explanation = "macOS starts this app for you, and the mailctl command and your AI apps talk to it. " +
        "To check that it is working, run \u{201C}mailctl doctor\u{201D} in Terminal."
    // Finder and `open` start an app from launchd; a shell is its own parent.
    guard getppid() == 1 else {
        FileHandle.standardError.write(Data("MailCTL Capability Host runs in the background. \(explanation)\n".utf8))
        exit(0)
    }
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    application.activate(ignoringOtherApps: true)
    let alert = NSAlert()
    alert.messageText = "MailCTL Capability Host runs in the background"
    alert.informativeText = "There is nothing to open here. " + explanation
    alert.runModal()
    exit(0)
}

HostIO.ignoreBrokenPipe()

_ = NSApplication.shared
NSApp.setActivationPolicy(.accessory)

var socketOverride: String?
var index = 1
let arguments = CommandLine.arguments
while index < arguments.count {
    let item = arguments[index]
    if item == "--socket", index + 1 < arguments.count {
        socketOverride = arguments[index + 1]
        index += 2
        continue
    }
    index += 1
}

if let socketOverride {
    setenv("MAILCTL_SUPPORT_DIR", URL(fileURLWithPath: socketOverride).deletingLastPathComponent().path, 1)
}
guard let server = HostRuntime.start(socketOverride: socketOverride) else { exit(1) }
// Run the full AppKit event loop, not a bare run loop. macOS registers this
// process as an app; one that never finishes launching cannot answer Finder,
// which then says it "is not open anymore" when someone opens it.
withExtendedLifetime(server) {
    NSApp.run()
}
