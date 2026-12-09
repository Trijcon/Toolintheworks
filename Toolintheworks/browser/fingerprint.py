"""Browser fingerprint inspection and consistency assessment.
unfinished as of yet

import json

INSPECT_JS = """() => ({
    navigator: {
        userAgent: navigator.userAgent,
        platform: navigator.platform,
        languages: Array.from(navigator.languages),
        language: navigator.language,
        hardwareConcurrency: navigator.hardwareConcurrency,
        deviceMemory: navigator.deviceMemory,
        webdriver: navigator.webdriver,
        maxTouchPoints: navigator.maxTouchPoints,
        cookieEnabled: navigator.cookieEnabled,
        doNotTrack: navigator.doNotTrack,
    },
    screen: {
        width: screen.width,
        height: screen.height,
        availWidth: screen.availWidth,
        availHeight: screen.availHeight,
        colorDepth: screen.colorDepth,
        pixelDepth: screen.pixelDepth,
    },
    window: {
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        outerWidth: window.outerWidth,
        outerHeight: window.outerHeight,
        devicePixelRatio: window.devicePixelRatio,
    },
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    webgl: (() => {
        try {
            const canvas = document.createElement('canvas');
            const gl = canvas.getContext('webgl') ||
                       canvas.getContext('experimental-webgl');
            if (!gl) return {vendor: null, renderer: null};
            const ext = gl.getExtension('WEBGL_debug_renderer_info');
            if (!ext) return {vendor: gl.getParameter(gl.VENDOR),
                              renderer: gl.getParameter(gl.RENDERER)};
            return {
                vendor: gl.getParameter(ext.UNMASKED_VENDOR_WEBGL),
                renderer: gl.getParameter(ext.UNMASKED_RENDERER_WEBGL),
            };
        } catch (e) { return {vendor: null, renderer: null}; }
    })(),
    fonts: (() => {
        const base = ['monospace', 'sans-serif', 'serif'];
        const candidates = ['Arial', 'Courier New', 'Georgia', 'Helvetica',
            'Impact', 'Times New Roman', 'Trebuchet MS', 'Verdana',
            'Comic Sans MS', 'Consolas', 'Segoe UI', 'Roboto', 'Ubuntu',
            'Liberation Sans', 'DejaVu Sans', 'Noto Sans', 'Noto Mono'];
        const test = 'mmmmmmmmmmlli';
        const found = [];
        for (const font of candidates) {
            for (const b of base) {
                try {
                    const ctx = document.createElement('canvas').getContext('2d');
                    ctx.font = `72px ${b}`;
                    const w1 = ctx.measureText(test).width;
                    ctx.font = `72px '${font}', ${b}`;
                    const w2 = ctx.measureText(test).width;
                    if (Math.abs(w1 - w2) > 0.5) { found.push(font); break; }
                } catch (e) {}
            }
        }
        return found;
    })(),
})"""


async def inspect(page) -> dict:
    """Collect the browser fingerprint from ``page``. Returns the raw
    inspection dict (navigator, screen, window, timezone, webgl, fonts)."""
    return await page.evaluate(INSPECT_JS)


# -- consistency rules --------------------------------------------------------
# Each rule: (rule_id, severity, check(fingerprint) -> str | None)
# Returns a message when the rule flags an issue; None when it passes.

RULES = [
    ("webdriver-exposed", "warn",
     lambda fp: "navigator.webdriver is true (automation flag exposed)"
                if fp.get("navigator", {}).get("webdriver") else None),

    ("ua-platform-mismatch", "fail",
     lambda fp: _ua_platform_mismatch(fp)),

    ("screen-viewport-mismatch", "warn",
     lambda fp: _screen_viewport(fp)),

    ("timezone-locale-mismatch", "warn",
     lambda fp: _timezone_locale(fp)),

    ("touch-without-mobile", "warn",
     lambda fp: (f"maxTouchPoints={fp['navigator']['maxTouchPoints']} on a "
                 f"non-mobile UA")
                if fp.get("navigator", {}).get("maxTouchPoints", 0) > 0
                and "Mobile" not in fp.get("navigator", {}).get("userAgent", "")
                else None),

    ("no-fonts-detected", "info",
     lambda fp: "no custom fonts detected (headless or minimal install)"
                if not fp.get("fonts") else None),

    ("webgl-missing", "info",
     lambda fp: "WebGL unavailable (software rendering or blocked)"
                if fp.get("webgl", {}).get("renderer") is None else None),
]


def _ua_platform_mismatch(fp):
    ua = fp.get("navigator", {}).get("user_agent", "")
    platform = fp.get("navigator", {}).get("platform", "")
    pairs = [("Windows NT", "Win32"), ("Macintosh", "MacIntel"),
             ("Linux", "Linux")]
    for marker, expected in pairs:
        if marker in ua and not platform.startswith(expected):
            return (f"UA says {marker} but navigator.platform is {platform!r}")
    return None


def _screen_viewport(fp):
    screen = fp.get("screen", {})
    window = fp.get("window", {})
    sw, sh = screen.get("width"), screen.get("height")
    iw, ih = window.get("innerWidth"), window.get("innerHeight")
    if sw and iw and (iw > sw or ih > sh):
        return (f"viewport {iw}x{ih} exceeds screen {sw}x{sh} "
                "(inconsistent window/screen configuration)")
    return None


def _timezone_locale(fp):
    tz = fp.get("timezone", "")
    lang = fp.get("navigator", {}).get("language", "")
    if not tz or not lang:
        return None
    tz_prefix = tz.split("/")[0] if "/" in tz else tz
    known = {"America": ("en-US", "en-CA", "es-MX", "pt-BR"),
             "Europe": ("en-GB", "de-DE", "fr-FR", "es-ES", "it-IT", "en-IE"),
             "Asia": ("ja-JP", "ko-KR", "zh-CN", "zh-TW", "hi-IN", "th-TH"),
             "Australia": ("en-AU", "en-NZ")}
    expected = known.get(tz_prefix)
    if expected and lang not in expected:
        return (f"timezone {tz} with language {lang!r} "
                "(possible locale/timezone inconsistency)")
    return None


def assess(fingerprint: dict) -> list:
    """Run all consistency rules against a fingerprint dict. Returns a
    list of findings: ``{"rule", "severity", "detail"}``."""
    findings = []
    for rule_id, severity, check in RULES:
        try:
            detail = check(fingerprint)
        except Exception:
            detail = f"rule {rule_id!r} raised an exception"
        if detail is not None:
            findings.append({"rule": rule_id, "severity": severity,
                             "detail": detail})
    return findings


def format_report(fingerprint: dict, findings: list) -> str:
    """One-line-per-finding report, concise."""
    nav = fingerprint.get("navigator", {})
    lines = [
        f"UA: {nav.get('user_agent', '?')}",
        f"platform: {nav.get('platform', '?')}  "
        f"languages: {nav.get('languages', '?')}  "
        f"timezone: {fingerprint.get('timezone', '?')}",
        f"screen: {fingerprint.get('screen', {}).get('width')}x"
        f"{fingerprint.get('screen', {}).get('height')}  "
        f"viewport: {fingerprint.get('window', {}).get('innerWidth')}x"
        f"{fingerprint.get('window', {}).get('innerHeight')}  "
        f"webdriver: {nav.get('webdriver')}  "
        f"fonts: {len(fingerprint.get('fonts', []))} detected  "
        f"WebGL renderer: {fingerprint.get('webgl', {}).get('renderer', '?')}",
    ]
    if findings:
        lines.append(f"findings ({len(findings)}):")
        for f in findings:
            lines.append(f"  [{f['severity']}] {f['rule']}: {f['detail']}")
    else:
        lines.append("no inconsistencies detected")
    return "\n".join(lines)
