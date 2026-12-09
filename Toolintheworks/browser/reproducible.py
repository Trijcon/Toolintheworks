"""Reproducible rendering environment for Chromium.

Composes launch args and init scripts that produce deterministic
rendering output on the same platform and architecture. Fonts must be
installed separately (see font management requirements).
"""

REPRODUCIBLE_ARGS = [
    "--use-gl=swiftshader",
    "--force-color-profile=srgb",
    "--disable-font-subpixel-positioning",
    "--disable-lcd-text",
    "--disable-partial-raster",
]

REPRODUCIBLE_ENV = {
    "_rendering": {"canvas_seed": 0, "audio_seed": 0},
}


def reproducible_env(base_env: dict | None = None) -> dict:
    """Compose a reproducible rendering environment: the launch args
    that produce deterministic output plus the base environment's
    existing settings. Does not override user-specified keys."""
    env = dict(base_env or {})
    args = set(env.get("args", []))
    args.update(REPRODUCIBLE_ARGS)
    env["args"] = sorted(args)
    for key, value in REPRODUCIBLE_ENV.items():
        env.setdefault(key, value)
    return env
