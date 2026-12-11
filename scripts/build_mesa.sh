#!/bin/bash
# Build the VM's software GL stack: Mesa $MESA_VERSION llvmpipe (kms_swrast) + libdrm + libwayland,
# installed under the prefix it has inside the VM (/usr/src/mesa on the vmkit disk).
#
# The firmware ships Intel-only GL.  llvmpipe gained multisampling in Mesa 20.1, and the firmware's
# navigation app requires a 2x multisampled EGL config: Mesa 18 has none ("eglChooseConfig Error :
# 0x3000"), stock Mesa 20.3 offers only 4x ("Failed to select config"), so
# mesa/patch_llvmpipe_msaa2x.py adds 2x.
#
# Built in debian:9 (glibc 2.24 <= the firmware's glibc 2.25).  Output: build/mesa-kit/mesa  (~10 min)
set -euo pipefail
source "$(dirname "$0")/common.sh"; need docker
"$ROOT/scripts/fetch_sources.sh" mesa    # download (if not cached) and verify the tarballs, on the host
mkdir -p "$BUILD/mesa-kit"
sudo docker run --rm -v "$BUILD":/out -v "$ROOT/mesa":/src:ro -v "$ROOT/config":/conf:ro \
  -e MESA="$MESA_VERSION" -e WL="$WAYLAND_VERSION" -e WLP="$WAYLAND_PROTOCOLS_VERSION" -e DRM="$LIBDRM_VERSION" \
  -e OWNER="$(id -u):$(id -g)" debian:9 bash -euc '
  P=/usr/src/mesa
  printf "deb http://archive.debian.org/debian stretch main\ndeb http://archive.debian.org/debian-security stretch/updates main\n" > /etc/apt/sources.list
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o Acquire::Check-Valid-Until=false update >/dev/null
  apt-get install -y --allow-unauthenticated --no-install-recommends build-essential pkg-config python3 python3-pip \
     python3-setuptools python3-wheel bison flex zlib1g-dev libexpat1-dev libelf-dev libffi-dev libxml2-dev wget \
     ca-certificates xz-utils patchelf gettext llvm-7-dev libedit-dev >/dev/null
  ln -sf /usr/bin/llvm-config-7 /usr/local/bin/llvm-config
  pip3 install -q "meson==0.56.2" "ninja==1.10.0.post2" "mako==1.1.6" 2>&1 | tail -2
  export PATH=/usr/local/bin:$PATH PKG_CONFIG_PATH=$P/lib/pkgconfig:$P/share/pkgconfig LDFLAGS="-Wl,-rpath,$P/lib"
  # nothing is downloaded here: the tarballs come from the cache and are checked once more
  get() { ( cd /out/src-cache && grep "  $1\$" /conf/sources.sha256 | sha256sum -c - ); tar xf /out/src-cache/$1 -C /tmp; }
  cd /tmp
  get wayland-$WL.tar.xz
  get wayland-protocols-$WLP.tar.xz
  get libdrm-$DRM.tar.xz
  get mesa-$MESA.tar.xz
  ( cd wayland-$WL && ./configure --prefix=$P --libdir=$P/lib --disable-documentation --disable-static >/dev/null && make -j$(nproc) >/dev/null 2>&1 && make install >/dev/null ) && echo WAYLAND_OK
  ( cd wayland-protocols-$WLP && ./configure --prefix=$P >/dev/null && make install >/dev/null ) && echo WLPROTO_OK
  ( cd libdrm-$DRM && meson build --prefix=$P --libdir=lib -Dintel=false -Dradeon=false -Damdgpu=false -Dnouveau=false -Dvmwgfx=false \
       -Dcairo-tests=false -Dman-pages=false -Dvalgrind=false -Dudev=false >/dev/null && ninja -C build install >/dev/null ) && echo LIBDRM_OK
  cd mesa-$MESA
  for p in /src/patch_*.py; do python3 $p .; done
  meson build --prefix=$P --libdir=lib --buildtype=release -Ddri-drivers= -Dgallium-drivers=swrast -Dvulkan-drivers= \
     -Dplatforms=wayland -Dglx=disabled -Degl=enabled -Dgbm=enabled -Dgles1=enabled -Dgles2=enabled -Dopengl=true \
     -Dllvm=enabled -Dshared-llvm=enabled -Dshared-glapi=enabled -Ddri3=disabled -Dgallium-vdpau=disabled -Dgallium-xvmc=disabled \
     -Dgallium-omx=disabled -Dgallium-va=disabled -Dgallium-xa=disabled -Dgallium-nine=false -Dlibunwind=disabled -Dlmsensors=disabled \
     -Dvalgrind=disabled -Dzstd=disabled > /out/mesa-kit/meson.log 2>&1 || { tail -30 /out/mesa-kit/meson.log; exit 1; }
  ninja -C build install > /out/mesa-kit/ninja.log 2>&1 || { grep -B2 -A12 "FAILED\|error:" /out/mesa-kit/ninja.log | head -60; exit 1; }
  echo MESA_OK
  # runtime libraries the firmware lacks (or has older): shipped next to Mesa
  for l in libLLVM-7.so.1 libedit.so.2 libbsd.so.0 libstdc++.so.6 libffi.so.6; do
    f=$(ldconfig -p | awk -v l=$l "\$1==l{print \$NF; exit}"); [ -n "$f" ] && cp -L "$f" $P/lib/$l && echo "bundled $l"
  done
  for f in $(find $P/lib -type f \( -name "*.so" -o -name "*.so.*" \)); do patchelf --set-rpath $P/lib "$f" 2>/dev/null || true; done
  rm -rf $P/include $P/share/man $P/share/aclocal $P/lib/*.la $P/bin
  rm -rf /out/mesa-kit/mesa; cp -a $P /out/mesa-kit/mesa; chown -R $OWNER /out/mesa-kit
  echo MESA_KIT_DONE
'
