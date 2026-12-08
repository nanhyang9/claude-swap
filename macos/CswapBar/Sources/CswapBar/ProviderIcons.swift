import AppKit
import SwiftUI

/// Brand-style monochrome/tinted vector icons for Claude, ChatGPT, and Gemini.
///
/// Drawn with CoreGraphics in a normalized 24×24 coordinate space so the exact
/// same vector geometry renders crisply both as macOS menu bar template images
/// (`NSImage`, auto-adapting to Light/Dark menu bars) and as SwiftUI views in
/// the popover cards and settings.
enum ServiceProvider: CaseIterable, Hashable {
    case claude
    case chatgpt
    case gemini

    /// Subtle brand accent used inside the popover (menu bar stays template monochrome).
    var accentColor: Color {
        switch self {
        case .claude:
            return Theme.dynamic(light: (0.80, 0.41, 0.27), dark: (0.91, 0.55, 0.41))
        case .chatgpt:
            return Theme.dynamic(light: (0.06, 0.56, 0.44), dark: (0.20, 0.78, 0.62))
        case .gemini:
            return Theme.dynamic(light: (0.25, 0.45, 0.90), dark: (0.48, 0.64, 1.00))
        }
    }

    /// Draws the provider mark into a 24×24 top-left-origin graphics context
    /// using the current fill/stroke color.
    func draw(in ctx: CGContext, size: CGFloat) {
        ctx.saveGState()
        let scale = size / 24.0
        ctx.scaleBy(x: scale, y: scale)
        switch self {
        case .claude:
            Self.drawClaude(in: ctx)
        case .chatgpt:
            Self.drawChatGPT(in: ctx)
        case .gemini:
            Self.drawGemini(in: ctx)
        }
        ctx.restoreGState()
    }

    /// Template `NSImage` for the macOS menu bar (automatically white on dark
    /// menu bars and black on light menu bars).
    func menuBarImage(size: CGFloat = 13) -> NSImage {
        let img = NSImage(size: NSSize(width: size, height: size), flipped: true) { _ in
            guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
            ctx.setFillColor(NSColor.black.cgColor)
            ctx.setStrokeColor(NSColor.black.cgColor)
            self.draw(in: ctx, size: size)
            return true
        }
        img.isTemplate = true
        return img
    }

    /// Renders an entire menu bar item (`[icon] 42/18%  [icon] 23/61% ...`) as a
    /// single resolution-independent template `NSImage`.
    ///
    /// Using a template `button.image` guarantees native macOS tinting across
    /// Light/Dark menu bars, vibrant wallpapers, inactive displays, and button
    /// highlight states, with pixel-accurate icon-to-digit alignment.
    static func menuBarCompositeImage(segments: [UsageStore.MenuBarSegment]) -> NSImage {
        let iconSize: CGFloat = 13.0
        let iconTextGap: CGFloat = 3.5
        let segmentGap: CGFloat = 9.0
        let height: CGFloat = 18.0
        let font = NSFont.monospacedDigitSystemFont(ofSize: 13.0, weight: .medium)
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: NSColor.black,
        ]

        struct Measured {
            let provider: ServiceProvider
            let text: NSAttributedString
            let textSize: NSSize
        }

        let items: [Measured] = segments.map { seg in
            let full = (seg.label.map { !$0.isEmpty ? "\($0) \(seg.text)" : seg.text }) ?? seg.text
            let attr = NSAttributedString(string: full, attributes: attrs)
            return Measured(provider: seg.provider, text: attr, textSize: attr.size())
        }

        var totalWidth: CGFloat = 0
        for (idx, item) in items.enumerated() {
            if idx > 0 { totalWidth += segmentGap }
            totalWidth += iconSize + iconTextGap + ceil(item.textSize.width)
        }
        let size = NSSize(width: max(ceil(totalWidth), iconSize), height: height)

        let img = NSImage(size: size, flipped: true) { _ in
            guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
            var x: CGFloat = 0
            let iconY = (height - iconSize) / 2.0

            for (idx, item) in items.enumerated() {
                if idx > 0 { x += segmentGap }

                ctx.saveGState()
                ctx.translateBy(x: x, y: iconY)
                ctx.setFillColor(NSColor.black.cgColor)
                ctx.setStrokeColor(NSColor.black.cgColor)
                item.provider.draw(in: ctx, size: iconSize)
                ctx.restoreGState()

                x += iconSize + iconTextGap
                let textY = (height - item.textSize.height) / 2.0 - 0.5
                item.text.draw(at: NSPoint(x: x, y: textY))
                x += ceil(item.textSize.width)
            }
            return true
        }
        img.isTemplate = true
        return img
    }

    // MARK: - Vector drawings (24×24 canvas, top-left origin)

    /// Claude starburst: solid core with 10 radiating rounded spokes.
    private static func drawClaude(in ctx: CGContext) {
        let center = CGPoint(x: 12, y: 12)
        // Core hub
        ctx.addEllipse(in: CGRect(x: 8.8, y: 8.8, width: 6.4, height: 6.4))
        ctx.fillPath()

        // 10 radiating rays with slight length variation like Claude's organic spark.
        let count = 10
        ctx.setLineCap(.round)
        ctx.setLineWidth(2.15)
        for i in 0..<count {
            let angle = (CGFloat(i) * (2.0 * .pi / CGFloat(count))) - (.pi / 2.0) + 0.14
            let outerR: CGFloat = (i % 2 == 0) ? 10.4 : 9.1
            let innerR: CGFloat = 2.6
            let start = CGPoint(x: center.x + cos(angle) * innerR,
                                y: center.y + sin(angle) * innerR)
            let end = CGPoint(x: center.x + cos(angle) * outerR,
                              y: center.y + sin(angle) * outerR)
            ctx.move(to: start)
            ctx.addLine(to: end)
        }
        ctx.strokePath()
    }

    /// ChatGPT / OpenAI hexagonal 6-lobe interlocking knot.
    private static func drawChatGPT(in ctx: CGContext) {
        ctx.saveGState()
        ctx.translateBy(x: 12, y: 12)
        ctx.setLineCap(.round)
        ctx.setLineJoin(.round)
        ctx.setLineWidth(1.9)

        // Exact 6-fold symmetric rosette: 6 tangent chords forming the central
        // hollow hexagon, each flowing into a rounded outer petal arc.
        let rHex: CGFloat = 3.65       // inner hexagon circumradius
        let lobeDist: CGFloat = 5.35   // distance from origin to lobe arc center
        let lobeRadius: CGFloat = 4.65 // outer petal radius

        for k in 0..<6 {
            ctx.saveGState()
            ctx.rotate(by: CGFloat(k) * (.pi / 3.0))

            // Outer circular lobe centered at (0, -lobeDist), spanning the
            // visible outer arc and connecting into the neighboring chord.
            let arcCenter = CGPoint(x: 0, y: -lobeDist)
            let path = CGMutablePath()
            // Start on the inner hexagon edge, run up into the lobe arc
            let hexStart = CGPoint(x: -rHex * cos(.pi / 6), y: -rHex * sin(.pi / 6))
            let hexEnd = CGPoint(x: 0, y: -rHex)
            let lobeEntry = CGPoint(x: -lobeRadius * cos(.pi / 6),
                                    y: -lobeDist + lobeRadius * sin(.pi / 6))
            path.move(to: hexEnd)
            path.addLine(to: hexStart)
            // Straight tangent up to lobe entry and round the outer cap
            path.move(to: hexStart)
            path.addLine(to: lobeEntry)
            path.addArc(center: arcCenter,
                        radius: lobeRadius,
                        startAngle: .pi - .pi / 6,
                        endAngle: -.pi / 6,
                        clockwise: false)
            ctx.addPath(path)
            ctx.strokePath()

            ctx.restoreGState()
        }
        ctx.restoreGState()
    }

    /// Gemini 4-point concave sparkle star (optically balanced for 13pt menu bar).
    private static func drawGemini(in ctx: CGContext) {
        let path = CGMutablePath()
        let lo: CGFloat = 0.8
        let hi: CGFloat = 23.2
        let mid: CGFloat = 12.0
        let cIn: CGFloat = 7.6
        let cOut: CGFloat = 16.4

        path.move(to: CGPoint(x: mid, y: lo))
        path.addCurve(to: CGPoint(x: hi, y: mid),
                      control1: CGPoint(x: mid, y: cIn),
                      control2: CGPoint(x: cOut, y: mid))
        path.addCurve(to: CGPoint(x: mid, y: hi),
                      control1: CGPoint(x: cOut, y: mid),
                      control2: CGPoint(x: mid, y: cOut))
        path.addCurve(to: CGPoint(x: lo, y: mid),
                      control1: CGPoint(x: mid, y: cOut),
                      control2: CGPoint(x: cIn, y: mid))
        path.addCurve(to: CGPoint(x: mid, y: lo),
                      control1: CGPoint(x: cIn, y: mid),
                      control2: CGPoint(x: mid, y: cIn))
        path.closeSubpath()

        ctx.addPath(path)
        ctx.fillPath()
    }
}

/// SwiftUI view rendering a crisp vector `ServiceProvider` icon.
struct ProviderIconView: View {
    let provider: ServiceProvider
    var size: CGFloat = 14
    var tinted: Bool = true

    var body: some View {
        Image(nsImage: provider.menuBarImage(size: size))
            .renderingMode(.template)
            .resizable()
            .interpolation(.high)
            .aspectRatio(contentMode: .fit)
            .frame(width: size, height: size)
            .foregroundStyle(tinted ? provider.accentColor : Color.primary)
    }
}
