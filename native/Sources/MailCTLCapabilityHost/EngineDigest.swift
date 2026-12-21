// The SHA-256 of `Contents/Resources/mailctl-engine.zip`, the read engine's
// Python code, as the build packed it. See EngineArchive in PythonRunner.swift.
//
// scripts/build_distribution.py replaces the empty value below in its own copy
// of this package before it compiles the host, so the digest is part of the
// signed executable and no file in the app can change it. The checkout keeps
// the empty value: a host built with a plain `swift build` refuses every read.
let packagedEngineSHA256 = ""
