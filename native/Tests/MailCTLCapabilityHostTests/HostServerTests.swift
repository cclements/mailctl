import Darwin
import Foundation
import Testing

@testable import MailCTLCapabilityHost

/// The socket server, on a socket of its own. The handler stands in for the
/// Python engine, so nothing here starts Python or talks to Mail.
@Suite struct HostServerTests {
    /// A caller who hangs up during a read (Ctrl-C, or an MCP client that
    /// gave up) used to hold the single-flight slot until the read finished
    /// or reached its deadline, three minutes at most, and every command in
    /// between was refused as busy.
    @Test func aClientThatHangsUpFreesTheSlotAtOnce() throws {
        let temporary = try #require(canonicalPath(URL(fileURLWithPath: NSTemporaryDirectory())))
        let directory = URL(fileURLWithPath: temporary).appendingPathComponent("mailctl-\(UUID().uuidString.prefix(8))")
        defer { try? FileManager.default.removeItem(at: directory) }
        let path = directory.appendingPathComponent("host.sock")

        // The held request reads until its client hangs up, or for ten
        // seconds. Any other answers at once.
        let started = DispatchSemaphore(value: 0)
        let server = HostServer(socketPath: path, requiresFlight: { _ in true }) { request, hungUp in
            if request["hold"] as? Bool == true {
                started.signal()
                let giveUp = Date().addingTimeInterval(10)
                while !hungUp(), Date() < giveUp { Thread.sleep(forTimeInterval: 0.02) }
            }
            return ["status": "ok"]
        }
        try server.start()

        func connected() throws -> Int32 {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            var address = sockaddr_un()
            address.sun_family = sa_family_t(AF_UNIX)
            HostIO.fillUnixPath(&address, path.path)
            let status = withUnsafePointer(to: &address) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            try #require(status == 0)
            return fd
        }

        let first = try connected()
        try HostIO.writeAll(first, try HostIO.encodeObject(["operation": "run", "hold": true]))
        try #require(started.wait(timeout: .now() + 5) == .success)
        let hungUpAt = Date()
        close(first)

        // The next caller can arrive a moment before the slot is free. It is
        // told the host is busy then, and retries, as the client does.
        var answer: [String: Any] = [:]
        repeat {
            let second = try connected()
            defer { close(second) }
            try HostIO.writeAll(second, try HostIO.encodeObject(["operation": "run"]))
            answer = try HostIO.readObject(second)
            if answer["code"] as? String == "capability_host_busy" { Thread.sleep(forTimeInterval: 0.05) }
        } while answer["code"] as? String == "capability_host_busy" && Date().timeIntervalSince(hungUpAt) < 5
        #expect(answer["status"] as? String == "ok")
        #expect(Date().timeIntervalSince(hungUpAt) < 2)
    }
}
