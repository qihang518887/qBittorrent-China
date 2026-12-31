FROM alpine:3.22 AS build
RUN apk add --no-cache build-base linux-headers cmake ninja git curl perl python3 \
    pkgconf xz boost-dev openssl-dev openssl-libs-static zlib-dev zlib-static
ENV CMAKE_BUILD_PARALLEL_LEVEL=3 CMAKE_PREFIX_PATH=/opt/qbt
WORKDIR /build

# Native musl build. Qt's tools run on the same architecture as the final executable.
ARG QT=6.8.3
RUN set -eu; for module in qtbase qttools; do \
      file="$module-everywhere-src-$QT.tar.xz"; \
      curl -fSL --retry 3 "https://download.qt.io/archive/qt/6.8/$QT/submodules/$file" -o "$file"; \
    done; \
    echo "56001b905601bb9023d399f3ba780d7fa940f3e4861e496a7c490331f49e0b80  qtbase-everywhere-src-$QT.tar.xz" | sha256sum -c -; \
    echo "02a4e219248b94f1333df843d25763f35251c1074cdc4fb5bda67d340f8c8b3a  qttools-everywhere-src-$QT.tar.xz" | sha256sum -c -; \
    tar -xf "qtbase-everywhere-src-$QT.tar.xz"; tar -xf "qttools-everywhere-src-$QT.tar.xz"
RUN mkdir base && cd base && ../qtbase-everywhere-src-${QT}/configure \
    -prefix /opt/qbt -release -static -no-gui -no-widgets -no-dbus -no-icu \
    -no-glib -no-zstd -qt-pcre -qt-sqlite -openssl-linked -nomake examples -nomake tests \
    -- -DOPENSSL_USE_STATIC_LIBS=ON -DZLIB_USE_STATIC_LIBS=ON \
    && cmake --build . && cmake --install .
RUN mkdir tools && cd tools && /opt/qbt/bin/qt-configure-module ../qttools-everywhere-src-${QT} \
    -- -DFEATURE_linguist=ON -DFEATURE_assistant=OFF -DFEATURE_designer=OFF \
    && cmake --build . && cmake --install .

COPY patches/libtorrent/linux-tcp-port-reuse.patch /build/linux-tcp-port-reuse.patch
RUN git clone --depth 1 --branch v2.1.3 --recurse-submodules --shallow-submodules \
      https://github.com/arvidn/libtorrent.git lt \
    && test "$(git -C lt rev-parse HEAD)" = 87b77c039e98200e0e7625ddc5bdc55b44c7f2c1 \
    && git -C lt apply /build/linux-tcp-port-reuse.patch \
    && cmake -S lt -B lt-build -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_INSTALL_PREFIX=/opt/qbt -DBUILD_SHARED_LIBS=OFF -Dstatic_runtime=ON \
      -DOPENSSL_USE_STATIC_LIBS=ON -DZLIB_USE_STATIC_LIBS=ON -Ddeprecated-functions=OFF \
    && cmake --build lt-build && cmake --install lt-build

# CMake generates src/base/version.h in the source tree. Keep the host checkout read-only.
CMD ["sh", "-ec", "cp -R /src source && cmake -S source -B app -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DGUI=OFF -DWEBUI=ON -DSTACKTRACE=OFF -DBUILD_SHARED_LIBS=OFF \
      -DOPENSSL_USE_STATIC_LIBS=ON -DZLIB_USE_STATIC_LIBS=ON -DCMAKE_EXE_LINKER_FLAGS='-static -s' \
    && cmake --build app && sccache --stop-server && cp app/qbittorrent-nox /out/"]
