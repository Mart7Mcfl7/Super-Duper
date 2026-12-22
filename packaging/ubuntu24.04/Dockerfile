# Build environment for the released AppImage: Ubuntu 24.04 (glibc 2.39, Python 3.12),
# so the app also runs on systems older than the developer's own. Used by
# packaging/build-release.sh.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
# Python and build tools, then the system libraries Qt loads (PyInstaller copies the ones
# it finds into the bundle): X11/Wayland, OpenGL, sound, fonts and the GTK theme.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-dev libpython3.12t64 binutils file curl ca-certificates xz-utils desktop-file-utils \
        libgl1 libegl1 libopengl0 libgbm1 libdrm2 libglib2.0-0t64 libdbus-1-3 \
        libfontconfig1 libfreetype6 fonts-dejavu-core \
        libx11-xcb1 libxkbcommon0 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
        libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-shm0 libxcb-sync1 \
        libxcb-util1 libxcb-xfixes0 libxcb-xkb1 libxcb-glx0 \
        libwayland-client0 libwayland-cursor0 libwayland-egl1 \
        libva2 libva-drm2 libva-x11-2 libpulse0 libasound2t64 libgtk-3-0t64 \
        libxcomposite1 libxdamage1 libxrandr2 libxi6 libxtst6 libgssapi-krb5-2 \
    && rm -rf /var/lib/apt/lists/*
