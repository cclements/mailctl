import Foundation

enum MailCTLInfo {
    static let protocolVersion = 1
    /// The version of the outcome contract: how this host says what came of
    /// a change. A client states the version it reads in a `mailEvent`
    /// request, as `outcomes`, and the host states its own in every answer
    /// to one. An older build is version 1 and states nothing. Version 2
    /// added the unknown outcome (`changed: null`, `outcome_unknown`). See
    /// `WriteOutcome.clientReadsOutcomes`.
    static let outcomesVersion = 2
    static let scope = "mail-read"
    static let bundleIdentifier = "net.macstories.mailctl.capability-host-2"
    static let hostAppName = "MailCTL Capability Host.app"
}

enum HostOperation: String {
    case ping
    case status
    case permissionStatus
    case openFullDiskAccess
    case run
    /// Whether macOS lets this bundle send Apple Mail an Apple Event, and the
    /// only way to raise that consent alert on purpose. Sends nothing to Mail.
    case automationStatus
    /// One change, asked of Mail itself. See MailBridge.swift.
    case mailEvent
}

enum HostError: Error {
    case protocolMismatch
    case invalidArgument(String)
    case invalidFrame
    case payloadTooLarge
    case hostUnhealthy(String)
    /// The caller's deadline passed, or the caller hung up, and the host
    /// stopped the read. The host is healthy: the read is worth trying again.
    case timeout(String)
    case readOnly(String)
    case fullDiskAccess
    /// Mail, or macOS on Mail's behalf, refused, or Mail was asked and did
    /// not confirm. Carries the bridge's own code and words so the client can
    /// tell `automation_denied` from a lost message, and `cause` when the
    /// code is one that stands for several failures (see WriteOutcome.wire).
    case mailBridge(String, String, cause: String?)
    /// A change was asked for by a client that does not read this host's
    /// answers to one (`WriteOutcome.clientReadsOutcomes`). Mail was asked
    /// nothing.
    case clientOutdated

    var code: String {
        switch self {
        case .protocolMismatch: return "protocol_mismatch"
        case .invalidArgument: return "invalid_argument"
        case .invalidFrame: return "invalid_frame"
        case .payloadTooLarge: return "payload_too_large"
        case .hostUnhealthy: return "capability_host_unhealthy"
        case .timeout: return "capability_host_timeout"
        case .readOnly: return "read_only"
        case .fullDiskAccess: return "full_disk_access"
        case .mailBridge(let code, _, _): return code
        case .clientOutdated: return "client_outdated"
        }
    }

    /// What to do about a refused client. It goes out as `fix`, which a
    /// client from an older build prints beside the message.
    static let clientOutdatedFix = (
        "Reconnect MailCTL in the app that ran this, or quit and reopen that app. It started " +
        "before MailCTL was upgraded and is still running the old client. If you ran `mailctl` " +
        "yourself, reinstall MailCTL so the command and the host are the same version."
    )

    var message: String {
        switch self {
        case .protocolMismatch:
            return "Capability Host protocol mismatch. Reinstall MailCTL, then run `mailctl doctor --for-agent --json`."
        case .invalidArgument(let detail):
            return detail
        case .invalidFrame:
            return "Capability Host returned an invalid IPC frame."
        case .payloadTooLarge:
            return "IPC payload exceeds its size limit."
        case .hostUnhealthy(let detail), .timeout(let detail):
            return detail
        case .readOnly(let verb):
            return "`mailctl \(verb)` is refused. Use a supported MailCTL command."
        case .fullDiskAccess:
            return "MailCTL Capability Host cannot read Apple Mail's data. " + FullDiskAccess.fix
        case .mailBridge(_, let detail, _):
            return detail
        case .clientOutdated:
            return (
                "This MailCTL client is older than MailCTL Capability Host, so the change was not " +
                "attempted and nothing in Mail changed. Reconnect or restart the app that runs it. " +
                "Reading mail still works."
            )
        }
    }

    func jsonObject() -> [String: Any] {
        var payload: [String: Any] = [
            "status": "error",
            "protocolVersion": MailCTLInfo.protocolVersion,
            "code": code,
            "message": message,
        ]
        if case .mailBridge(_, _, let cause?) = self {
            payload["cause"] = cause
        }
        // Both come from a `mailEvent` only, and every answer to one says
        // which outcome contract the host speaks (HostRuntime.handle).
        switch self {
        case .mailBridge, .clientOutdated:
            payload["outcomes"] = MailCTLInfo.outcomesVersion
        default:
            break
        }
        if case .clientOutdated = self {
            payload["fix"] = HostError.clientOutdatedFix
        }
        if case .fullDiskAccess = self {
            payload["fix"] = FullDiskAccess.fix
        }
        return payload
    }
}

enum HostedPolicy {
    static let hostedReads: Set<String> = [
        "inbox", "primary", "transactions", "updates", "promotions", "uncategorized",
        "categories", "accounts", "mailboxes", "mailbox", "smart-mailboxes", "vips",
        "flags", "rules", "signatures", "search", "recent", "unread", "flagged",
        "urgent", "high-impact", "follow-up", "remind-me", "send-later", "drafts",
        "show", "info", "thread", "body", "headers", "attachments", "links", "events",
        "unsubscribe-info", "summaries", "businesses", "senders", "stats", "schema", "index",
    ]
    /// Still unavailable: no one has built these yet. The client refuses
    /// them itself, so `run` does not take them either.
    static let reservedWrites: Set<String> = [
        "trash", "junk", "not-junk", "remind", "unremind", "unsubscribe",
        "categorize-sender",
    ]
    /// Built, and run in the client: each one reads the message out of the
    /// Envelope Index first, then asks Mail to make the change over an Apple
    /// Event. Neither half belongs in the engine, so `run` refuses them here.
    static let clientWrites: Set<String> = [
        "mark-read", "mark-unread", "flag", "unflag", "move", "archive",
        "draft-create", "reply-draft", "forward-draft", "mailbox-create",
        "rule-enable", "rule-disable",
    ]
    static let refused: Set<String> = [
        "send", "reply", "forward", "delete", "compose", "osascript",
    ]

    /// The same limits as `validate_hosted_argv` in
    /// mailctl/capability_policy.py: 1 to 128 arguments, no NUL byte, and
    /// at most 48 KiB of UTF-8 in all.
    static func validateArgv(_ argv: [String]) throws -> [String] {
        guard !argv.isEmpty, argv.count <= 128 else {
            throw HostError.invalidArgument("hosted argv must contain between 1 and 128 arguments")
        }
        if argv.contains(where: { $0.contains("\0") }) {
            throw HostError.invalidArgument("hosted argv contains a NUL byte")
        }
        if argv.reduce(0, { $0 + $1.utf8.count }) > 48 * 1024 {
            throw HostError.invalidArgument("hosted argv exceeds 48 KiB")
        }
        guard let command = argv.first(where: { !$0.hasPrefix("-") }) else {
            throw HostError.invalidArgument("hosted argv is missing a command")
        }
        if refused.contains(command) {
            throw HostError.readOnly(command)
        }
        guard hostedReads.contains(command) else {
            throw HostError.invalidArgument("command \(command) must run in the client")
        }
        return argv
    }

    static func commandScopePayload() -> [String: [String]] {
        [
            "local": [
                "splash", "help", "version", "doctor", "capabilities", "onboard",
                "permissions", "mcp", "completion", "open", "template",
            ].sorted(),
            "hosted": hostedReads.sorted(),
            "writes": clientWrites.sorted(),
            "reservedWrites": reservedWrites.sorted(),
            "refused": refused.sorted(),
        ]
    }
}

enum Paths {
    static func supportDirectory() -> URL {
        if let override = ProcessInfo.processInfo.environment["MAILCTL_SUPPORT_DIR"], !override.isEmpty {
            return URL(fileURLWithPath: override, isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/MailCTL", isDirectory: true)
    }

    static func socketPath() -> URL {
        if let override = ProcessInfo.processInfo.environment["MAILCTL_CAPABILITY_HOST_SOCKET"], !override.isEmpty {
            return URL(fileURLWithPath: override)
        }
        return supportDirectory().appendingPathComponent("capability-host.sock")
    }

    static func mailRoot() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Mail/V10", isDirectory: true)
    }

    static func envelopeIndex() -> URL {
        mailRoot().appendingPathComponent("MailData/Envelope Index")
    }

    static func accountsDatabase() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Accounts/Accounts4.sqlite")
    }

    static func mailContainerData() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Containers/com.apple.mail/Data", isDirectory: true)
    }
}
