// Draws the CastMyMovie app icon master (1024 x 1024 PNG).
//
//   swift macos/icon/make-icon.swift out.png
//
// make-icon.sh wraps this and turns the PNG into AppIcon.icns with sips and iconutil.
import AppKit

let size = 1024
let args = CommandLine.arguments
guard args.count == 2 else {
    FileHandle.standardError.write(Data("usage: make-icon.swift out.png\n".utf8))
    exit(2)
}

guard let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size, bitsPerSample: 8, samplesPerPixel: 4,
    hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)
else { fatalError("cannot create bitmap") }
rep.size = NSSize(width: size, height: size)  // 1 point = 1 pixel

guard let nsctx = NSGraphicsContext(bitmapImageRep: rep) else { fatalError("no context") }
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = nsctx
let ctx = nsctx.cgContext
ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)

func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(
        red: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
        blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
}

// The standard macOS icon grid: an 824 pt shape centred in the 1024 pt canvas (100 pt margin).
let plate = CGRect(x: 100, y: 100, width: 824, height: 824)

let space = CGColorSpaceCreateDeviceRGB()
let shape = CGPath(roundedRect: plate, cornerWidth: 186, cornerHeight: 186, transform: nil)

// 1. Soft drop shadow under the plate.
ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -14), blur: 28, color: color(0x000000, 0.35))
ctx.setFillColor(color(0x0A2A6B))
ctx.addPath(shape)
ctx.fillPath()
ctx.restoreGState()

// 2. Gradient plate: deep blue (top left) to cyan (bottom right).
ctx.saveGState()
ctx.addPath(shape)
ctx.clip()
let gradient = CGGradient(
    colorsSpace: space,
    colors: [color(0x0A1C7A), color(0x1456C8), color(0x19B6E8), color(0x4FE3F2)] as CFArray,
    locations: [0, 0.38, 0.78, 1])!
ctx.drawLinearGradient(
    gradient, start: CGPoint(x: plate.minX + 40, y: plate.maxY - 20),
    end: CGPoint(x: plate.maxX - 40, y: plate.minY + 20), options: [])
// a faint highlight along the top edge
let sheen = CGGradient(
    colorsSpace: space, colors: [color(0xFFFFFF, 0.10), color(0xFFFFFF, 0)] as CFArray, locations: [0, 1])!
ctx.drawLinearGradient(
    sheen, start: CGPoint(x: 0, y: plate.maxY), end: CGPoint(x: 0, y: plate.midY + 60), options: [])
ctx.restoreGState()

// 3. Foreground: a TV with a play triangle, and cast arcs in its lower-left corner.
let ink = color(0xFFFFFF)
let screenW: CGFloat = 580, screenH: CGFloat = 392
let screen = CGRect(x: 512 - screenW / 2, y: 512 - screenH / 2 + 34, width: screenW, height: screenH)
let stroke: CGFloat = 40

ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -10), blur: 18, color: color(0x03123A, 0.32))
ctx.beginTransparencyLayer(auxiliaryInfo: nil)  // one shadow for the whole group
ctx.setStrokeColor(ink)
ctx.setFillColor(ink)
ctx.setLineCap(.round)
ctx.setLineJoin(.round)

// Screen outline
ctx.setLineWidth(stroke)
ctx.addPath(CGPath(roundedRect: screen.insetBy(dx: stroke / 2, dy: stroke / 2), cornerWidth: 66, cornerHeight: 66, transform: nil))
ctx.strokePath()

// Stand
let standY = screen.minY - 56
ctx.move(to: CGPoint(x: 512 - 100, y: standY))
ctx.addLine(to: CGPoint(x: 512 + 100, y: standY))
ctx.strokePath()

// Play triangle (rounded by its own stroke), a little right of centre to balance the cast mark
let cx = screen.midX + 46, cy = screen.midY + 6, r: CGFloat = 64
let tri = CGMutablePath()
tri.move(to: CGPoint(x: cx - r * 0.72, y: cy + r))
tri.addLine(to: CGPoint(x: cx - r * 0.72, y: cy - r))
tri.addLine(to: CGPoint(x: cx + r * 1.0, y: cy))
tri.closeSubpath()
ctx.setLineWidth(30)
ctx.addPath(tri)
ctx.drawPath(using: .fillStroke)

// Cast mark: a dot and three arcs around the lower-left corner of the screen
let o = CGPoint(x: screen.minX + stroke + 46, y: screen.minY + stroke + 46)
ctx.setLineWidth(22)
ctx.addEllipse(in: CGRect(x: o.x - 13, y: o.y - 13, width: 26, height: 26))
ctx.fillPath()
for radius in [52.0, 94.0, 136.0] as [CGFloat] {
    ctx.addArc(center: o, radius: radius, startAngle: 4 * .pi / 180, endAngle: 86 * .pi / 180, clockwise: false)
    ctx.strokePath()
}
ctx.endTransparencyLayer()
ctx.restoreGState()

NSGraphicsContext.restoreGraphicsState()

guard let png = rep.representation(using: .png, properties: [:]) else { fatalError("png encode failed") }
try png.write(to: URL(fileURLWithPath: args[1]))
