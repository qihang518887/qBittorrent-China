FROM scratch
ADD assets/openwrt-24.10.5-x86-64-rootfs.tar.gz /
ADD assets/ipkdata/ /tmp/ipkdata/
ADD labin/ /root/labin/
RUN for f in /tmp/ipkdata/*.data.tar.gz; do tar -C / -xzf "$f"; done \
 && rm -rf /tmp/ipkdata \
 && chmod +x /root/labin/*.sh \
 && (/usr/sbin/miniupnpd --version || true) \
 && mkdir -p /var/run /var/log /tmp/selftest
CMD ["/bin/sh"]
