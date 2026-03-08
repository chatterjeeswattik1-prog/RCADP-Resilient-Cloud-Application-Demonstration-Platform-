FROM centos:stream9

RUN dnf install -y \
        nginx \
        stress-ng \
        util-linux \
        iproute \
        iptables \
        procps-ng \
        lsof \
        net-tools \
        bind-utils \
    && dnf clean all

COPY nginx.conf /etc/nginx/nginx.conf
COPY index.html /usr/share/nginx/html/index.html
COPY start.sh /start.sh

RUN mkdir -p /tmp/client_body /tmp/proxy /tmp/fastcgi /tmp/uwsgi /tmp/scgi && \
    chmod +x /start.sh

EXPOSE 8080

CMD ["/start.sh"]
