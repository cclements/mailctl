import Darwin
import Foundation

enum HostIO {
    static let listenBacklog: Int32 = 64
    static let maxRequestBytes = 12 * 1024 * 1024
    static let maxResponseBytes = 16 * 1024 * 1024

    static func ignoreBrokenPipe() {
        signal(SIGPIPE, SIG_IGN)
    }

    @discardableResult
    static func applyNoSIGPIPE(_ fd: Int32) -> Bool {
        var on: Int32 = 1
        return setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout.size(ofValue: on))) == 0
    }

    static func writeAll(_ fd: Int32, _ data: Data) throws {
        try data.withUnsafeBytes { raw in
            var sent = 0
            let bytes = raw.bindMemory(to: UInt8.self)
            while sent < bytes.count {
                let wrote = Darwin.write(fd, bytes.baseAddress!.advanced(by: sent), bytes.count - sent)
                if wrote <= 0 { throw HostError.invalidFrame }
                sent += wrote
            }
        }
    }

    static func readExact(_ fd: Int32, _ count: Int) throws -> Data {
        var data = Data(count: count)
        var readCount = 0
        while readCount < count {
            let got = data.withUnsafeMutableBytes { raw -> Int in
                Darwin.read(fd, raw.baseAddress!.advanced(by: readCount), count - readCount)
            }
            if got <= 0 { throw HostError.invalidFrame }
            readCount += got
        }
        return data
    }

    static func readUInt32(_ data: Data) -> UInt32 {
        var value: UInt32 = 0
        Swift.withUnsafeMutableBytes(of: &value) { dest in
            data.prefix(4).withUnsafeBytes { src in
                dest.copyBytes(from: src)
            }
        }
        return UInt32(bigEndian: value)
    }

    static func encodeObject(_ object: [String: Any]) throws -> Data {
        let body = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        if body.count > maxResponseBytes {
            throw HostError.payloadTooLarge
        }
        var header = Data(count: 4)
        var length = UInt32(body.count).bigEndian
        header.replaceSubrange(0..<4, with: Data(bytes: &length, count: 4))
        return header + body
    }

    static func readObject(_ fd: Int32) throws -> [String: Any] {
        let header = try readExact(fd, 4)
        let length = Int(readUInt32(header))
        guard length > 0, length <= maxRequestBytes else { throw HostError.invalidFrame }
        let body = try readExact(fd, length)
        let value = try JSONSerialization.jsonObject(with: body)
        guard let object = value as? [String: Any] else { throw HostError.invalidFrame }
        return object
    }

    static func fillUnixPath(_ addr: inout sockaddr_un, _ path: String) {
        let limit = MemoryLayout.size(ofValue: addr.sun_path)
        path.withCString { cString in
            withUnsafeMutableBytes(of: &addr.sun_path) { buffer in
                guard let base = buffer.baseAddress else { return }
                _ = strncpy(base.assumingMemoryBound(to: CChar.self), cString, limit)
            }
        }
    }
}
