// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "CastMyMovie",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(name: "CastMyMovie", path: "Sources/CastMyMovie")
    ]
)
