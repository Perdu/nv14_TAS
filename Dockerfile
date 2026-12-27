# Extended from https://github.com/clementgallet/libTAS/blob/master/Dockerfile

FROM debian:12 AS ruffle-builder

  # Dependencies
    RUN apt-get update && apt-get install -y \
          git \
          pkg-config \
          libasound2-dev \
          libudev-dev \
          libfontconfig-dev \
          libssl-dev \
          default-jre-headless \
          g++ \
          curl
    RUN curl https://sh.rustup.rs -sSf | sh -s -- -y

  # Installs
    RUN mkdir /root/src
    # pin version
    ARG RUFFLE_VERSION=nightly-2026-05-16
    RUN cd /root/src && git clone https://github.com/ruffle-rs/ruffle.git && cd ruffle && git checkout $RUFFLE_VERSION
    WORKDIR /root/src/ruffle
    ENV PATH="/root/.cargo/bin:${PATH}"
    RUN cargo build --release --package=ruffle_desktop


FROM debian:12 AS libtas-builder

  RUN dpkg --add-architecture i386

  # Dependencies
      RUN apt-get update && apt-get -y install \
    # build tools
      git wget build-essential automake pkg-config \
    # main
      libx11-dev libx11-xcb-dev qtbase5-dev libsdl2-dev libxcb1-dev libxcb-keysyms1-dev libxcb-xkb-dev libxcb-cursor-dev libxcb-randr0-dev libudev-dev libasound2-dev libavutil-dev libswresample-dev ffmpeg liblua5.4-dev libcap-dev libxcb-xinput-dev \
    # HUD
      libfreetype6-dev libfontconfig1-dev \
    # fonts
      libfreetype6-dev libfontconfig1-dev \
      fonts-liberation \
    # i386
      g++-multilib \
      libx11-6:i386 libx11-dev:i386 libx11-xcb1:i386 libx11-xcb-dev:i386 libasound2:i386 libasound2-dev:i386 libavutil57:i386 libswresample4:i386 libfreetype6:i386 libfreetype6-dev:i386 libfontconfig1:i386 libfontconfig1-dev:i386

  # Installs
    RUN mkdir /root/src
    # RUN cd /root/src && git clone https://github.com/clementgallet/libTAS.git
    # 1.4.7
    # ARG LIBTAS_VERSION=2ec098bb7df0b5f560951f3224b41294c9fc3a87
    # old working version
    ARG LIBTAS_VERSION=c10e59e7484833c8e3d7350a98c2f710e05cba6f
    # latest version (broken)
    # ARG LIBTAS_VERSION=85fbf57544352e4edcc7b1d46f62449f1d6d579c
    RUN cd /root/src && git clone https://github.com/Perdu/libTAS.git && cd /root/src/libTAS && git checkout $LIBTAS_VERSION
    WORKDIR /root/src/libTAS
    # RUN git fetch origin pull/667/head:pr-667 && git checkout pr-667
    # RUN git checkout v1.4.7
    RUN ./build.sh --skip-appimage --with-i386
    RUN cd ./build && make install


FROM debian:12-slim

  RUN apt-get update && apt-get install -y \
  # ruffle
    libasound2 \
    file \
  # libTAS
    libqt5widgets5 \
    libqt5gui5 \
    libqt5core5a \
    libqt5network5 \
    libqt5x11extras5 \
    liblua5.4-0 \
  # sending commands to libTAS socket
    python3 \
  # util
    xvfb

  # To get the ruffle binary from the former image, if cache is lost (to avoid changing its md5sum):
  # COPY --from=libtas_n:latest /usr/local/bin/ruffle_desktop /usr/local/bin/ruffle_desktop
  COPY --from=ruffle-builder /root/src/ruffle/target/release/ruffle_desktop /usr/local/bin/ruffle_desktop
  COPY --from=libtas-builder /root/src/libTAS/build/AppDir/usr/bin/libTAS /usr/local/bin/libTAS
  COPY --from=libtas-builder /root/src/libTAS/build/AppDir/usr/bin/libtas.so /usr/local/bin/libtas.so
  COPY --from=libtas-builder /root/src/libTAS/build/AppDir/usr/bin/libtas32.so /usr/local/bin/libtas32.so

  # n-related commands
    COPY external/n_v14.swf /home/
    RUN echo "/usr/local/bin/ruffle_desktop -g gl /home/n_v14_patched.swf\nlibTAS -i -n -L -r /home/n_levels/\${LEVEL}_rta.ltm --lua /home/lua/n_dump_ghost.lua /usr/local/bin/ruffle_desktop -g gl --no-gui --width 792 /home/n_v14.swf &\nLEVEL='00-0' ; libTAS -i -r /home/n_levels/\$LEVEL.ltm --lua /home/lua/n_start.lua /usr/local/bin/ruffle_desktop -g gl --no-gui --width 792 /home/n_v14_patched.swf &" > /root/.bash_history
    COPY docker/ruffle_desktop.ini /root/.config/libTAS/
    COPY docker/libTAS.ini /root/.config/libTAS/
    # Fixing the determinism bug: by adding the libopenh264 file manually, we avoid having to open ruffle manually every time
    COPY external/libopenh264-2.4.1-linux64.7.so /root/.cache/ruffle/video/
    # Use the .sol file. Remove for encoding
    COPY volume/n_tas_lowscores.sol /root/.local/share/ruffle/SharedObjects/localhost/n_v14b_userdata.sol
    RUN install -d -m 700 /tmp/libtas-control
    ENV LIBTAS_CONTROL_SOCKET=/tmp/libtas-control/control.sock

  # run
    WORKDIR /home
    CMD bash
