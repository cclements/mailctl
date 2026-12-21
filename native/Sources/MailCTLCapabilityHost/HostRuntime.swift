import Foundation

enum HostRuntime {
    /// Opens the socket and returns the running server, or nil after saying
    /// why it could not start. The caller keeps it alive and runs the app.
    static func start(socketOverride: String?) -> HostServer? {
        let socket = socketOverride.map { URL(fileURLWithPath: $0) } ?? Paths.socketPath()
        let server = HostServer(
            socketPath: socket,
            // `run` starts the Python engine and `mailEvent` drives Mail, so
            // those two take the slot: one at a time keeps two callers from
            // changing the same message at once, and keeps a change from
            // queueing behind a long read. Everything else answers from this
            // process and never waits. PythonRunner.run is called from one
            // place, in handle(_:).
            requiresFlight: {
                guard let operation = $0["operation"] as? String else { return false }
                return operation == HostOperation.run.rawValue
                    || operation == HostOperation.mailEvent.rawValue
            }
        ) { request, hungUp in
            try handle(request, hungUp: hungUp)
        }
        // No draft is in flight yet, so every attachment copy left in Mail's
        // container by an earlier run is stale. Only when the container is
        // granted: without it, touching another app's container can make
        // macOS ask.
        if FullDiskAccess.folders()["mailContainer"] == "authorized" {
            AttachmentCopies.sweep()
        }
        do {
            try server.start()
        } catch {
            FileHandle.standardError.write(Data("Error: \(error)\n".utf8))
            return nil
        }
        return server
    }

    static func handle(_ request: [String: Any], hungUp: () -> Bool = { false }) throws -> [String: Any] {
        let version = request["protocolVersion"] as? Int
        if version != MailCTLInfo.protocolVersion {
            throw HostError.protocolMismatch
        }
        guard let operationName = request["operation"] as? String,
              let operation = HostOperation(rawValue: operationName)
        else {
            throw HostError.invalidArgument("unknown host operation")
        }
        switch operation {
        case .ping:
            return ["status": "ok", "protocolVersion": MailCTLInfo.protocolVersion]
        case .status:
            return statusPayload()
        case .permissionStatus:
            return [
                "status": "ok",
                "protocolVersion": MailCTLInfo.protocolVersion,
                "permissions": FullDiskAccess.permissions(),
            ]
        case .openFullDiskAccess:
            let opened = FullDiskAccess.openSettings()
            return [
                "status": "ok",
                "protocolVersion": MailCTLInfo.protocolVersion,
                "opened": opened,
                "permissions": FullDiskAccess.permissions(),
            ]
        case .run:
            if FullDiskAccess.status() != "authorized" {
                throw HostError.fullDiskAccess
            }
            let argv = (request["argv"] as? [String]) ?? []
            let hosted = try HostedPolicy.validateArgv(argv)
            let deadline = request["deadlineEpoch"] as? Double
            let output = try PythonRunner.run(argv: hosted, deadlineEpoch: deadline, hungUp: hungUp)
            return [
                "status": "completed",
                "protocolVersion": MailCTLInfo.protocolVersion,
                "exitCode": output.exitCode,
                "stdoutBase64": output.stdout.base64EncodedString(),
                "stderrBase64": output.stderr.base64EncodedString(),
            ]
        case .automationStatus:
            // Reading this needs no Full Disk Access: Automation is a separate
            // grant and this asks TCC about it without touching the store.
            return MailBridge.automationPayload(ask: (request["ask"] as? Bool) ?? false)
        case .mailEvent:
            // Also no Full Disk Access gate. Mail does the work and Mail holds
            // the permission; the client resolved the message before it got
            // here, and that read went through `run`, which is gated.
            //
            // Every `mailEvent` asks Mail for a change, so the whole
            // operation is refused to a client that does not read the
            // answer correctly, whatever the verb, and before MailBridge
            // sees the request. Reads (`run`) are not touched.
            guard WriteOutcome.clientReadsOutcomes(request) else {
                throw HostError.clientOutdated
            }
            do {
                var answer = try MailBridge.handle(request)
                answer["outcomes"] = MailCTLInfo.outcomesVersion
                return answer
            } catch let failure as MailBridge.Failure {
                // A failure that leaves the outcome open says so in its code.
                let told = WriteOutcome.wire(code: failure.code, mayHaveActed: failure.mayHaveActed)
                throw HostError.mailBridge(told.code, failure.message, cause: told.cause)
            }
        }
    }

    static func statusPayload() -> [String: Any] {
        let fda = FullDiskAccess.status()
        let store = FullDiskAccess.storeProbe()
        let readable = (store["envelopeIndexReadable"] as? Bool) ?? false
        return [
            "status": "ok",
            "installed": true,
            "available": true,
            "ready": fda == "authorized",
            "fullReady": fda == "authorized" && readable,
            "running": true,
            "protocolVersion": MailCTLInfo.protocolVersion,
            "expectedProtocolVersion": MailCTLInfo.protocolVersion,
            "scope": MailCTLInfo.scope,
            "app": [
                "path": Bundle.main.bundlePath,
                "bundleId": MailCTLInfo.bundleIdentifier,
                "bundleIdentifier": MailCTLInfo.bundleIdentifier,
                "installed": true,
            ],
            "permissions": FullDiskAccess.permissions(),
            "store": store,
            "commandScope": HostedPolicy.commandScopePayload(),
            "error": NSNull(),
        ]
    }
}
