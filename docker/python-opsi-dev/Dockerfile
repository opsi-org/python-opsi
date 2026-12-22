FROM docker.uib.gmbh/opsi/dev/pybuilder:deb10-py3.13

ARG DEV_USER

ENV LC_ALL="en_US.UTF-8" \
	LANG="en_US.UTF-8" \
	LANGUAGE="en_US:en" \
	DEV_USER=${DEV_USER}

RUN apt-get update \
	&& apt-get --yes dist-upgrade\
	&& apt-get --yes install sudo zsh git openssh-client inetutils-ping \
	&& sed -i 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
	&& locale-gen \
	&& sh -c "$(wget -O- https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" \
	&& git clone https://github.com/zsh-users/zsh-autosuggestions /root/.oh-my-zsh/custom/plugins/zsh-autosuggestions \
	&& git clone https://github.com/zsh-users/zsh-syntax-highlighting.git /root/.oh-my-zsh/custom/plugins/zsh-syntax-highlighting \
	&& git clone --depth=1 https://github.com/romkatv/powerlevel10k.git /root/.oh-my-zsh/custom/themes/powerlevel10k \
	&& usermod -s /bin/zsh root

# Tools for the storage tests.
# Debian 10 provides neither sfdisk and lsblk of util-linux 2.37.2 or newer nor ms-sys 2.8.0, so they are built from source.
ARG UTIL_LINUX_VERSION=2.41.6
ARG UTIL_LINUX_SHA256=e596083744e746be7d2823b62b43f4418dd7bf56303b4dc09e6fe8112fe3d7ed
ARG MS_SYS_VERSION=2.8.0
ARG MS_SYS_SHA256=a902ee3ebd0cb7038ed077e3aa8a8c8335a6c472f5056d7e08af33d7e783f157

RUN apt-get update \
	&& apt-get --yes install --no-install-recommends ntfs-3g e2fsprogs dosfstools parted udev mount gcc make gettext xz-utils libncurses-dev \
	&& cd /tmp \
	&& wget -q "https://www.kernel.org/pub/linux/utils/util-linux/v${UTIL_LINUX_VERSION%.*}/util-linux-${UTIL_LINUX_VERSION}.tar.xz" \
	&& echo "${UTIL_LINUX_SHA256}  util-linux-${UTIL_LINUX_VERSION}.tar.xz" | sha256sum -c - \
	&& tar xf "util-linux-${UTIL_LINUX_VERSION}.tar.xz" \
	&& cd "util-linux-${UTIL_LINUX_VERSION}" \
	&& ./configure --prefix=/usr/local --disable-all-programs --disable-shared --enable-static --enable-fdisks --enable-lsblk \
		--enable-libfdisk --enable-libsmartcols --enable-libblkid --enable-libmount --enable-libuuid \
		--disable-nls --disable-asciidoc --without-python --without-readline --without-systemd --without-udev --disable-bash-completion \
	&& make -j"$(nproc)" sfdisk lsblk \
	&& install -m 755 sfdisk /usr/local/sbin/sfdisk \
	&& install -m 755 lsblk /usr/local/bin/lsblk \
	&& cd /tmp \
	&& wget -q -O "ms-sys-${MS_SYS_VERSION}.tar.gz" "https://sourceforge.net/projects/ms-sys/files/ms-sys-${MS_SYS_VERSION}.tar.gz" \
	&& echo "${MS_SYS_SHA256}  ms-sys-${MS_SYS_VERSION}.tar.gz" | sha256sum -c - \
	&& tar xzf "ms-sys-${MS_SYS_VERSION}.tar.gz" \
	&& make -C "ms-sys-${MS_SYS_VERSION}" PREFIX=/usr/local install \
	&& rm -rf /tmp/* /var/lib/apt/lists/* \
	&& sfdisk --version && lsblk --version && ms-sys --version && mkfs.ntfs --version && ntfsresize --version

COPY files/ /

RUN if [ -n "$DEV_USER" ] && [ "$DEV_USER" != "root" ]; then \
	useradd --create-home -s /bin/zsh ${DEV_USER} \
	&& echo "${DEV_USER} ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers \
	&& sed -i s'#secure_path=.*#secure_path="/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"#' /etc/sudoers \
	&& cp -a /root/.zshrc /root/.oh-my-zsh /root/.p10k.zsh  /root/.zsh_history /home/${DEV_USER}/ \
	&& chown -R ${DEV_USER}:${DEV_USER} /home/${DEV_USER} \
	&& chmod -R g-rww,o-rww /home/${DEV_USER}/.oh-my-zsh \
	; fi

WORKDIR /workspace
