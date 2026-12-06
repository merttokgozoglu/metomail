# Dovecot for the development and integration-test stack.
# Built from Debian rather than pulled, so it runs natively on amd64 and arm64.
FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends dovecot-imapd \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 1000 vmail && useradd -u 1000 -g 1000 -d /srv/mail -M vmail \
 && mkdir -p /srv/mail && chown vmail:vmail /srv/mail
COPY dovecot.conf /etc/dovecot/dovecot.conf
EXPOSE 143
CMD ["dovecot", "-F"]
