# PR CI Dashboard image.
FROM registry.access.redhat.com/ubi9/ubi:latest

RUN curl -fsSL https://cli.github.com/packages/rpm/gh-cli.repo -o /etc/yum.repos.d/gh-cli.repo && \
    dnf install -y python3.11 python3.11-pip jq gh openssl && \
    dnf clean all

WORKDIR /app
COPY . /app
RUN pip3.11 install --no-cache-dir /app && \
    useradd -m -u 1001 -g 0 -s /bin/bash dashboard && \
    mkdir -p /data && \
    chown -R 1001:0 /home/dashboard /data && \
    chmod -R g=u /home/dashboard /data

WORKDIR /home/dashboard
ENV HOME=/home/dashboard
USER 1001

ENV PR_CI_DASHBOARD_DB=/data/dashboard.db
ENV GITHUB_OAUTH_CLIENT_ID=Ov23liLmjAh5KwHYZyWZ
ENV GOOGLE_OAUTH_CLIENT_ID=816757612936-h46lulfebmbc7f3lkha4u7hpae3e9qmd.apps.googleusercontent.com
ENV GOOGLE_OAUTH_HOSTED_DOMAIN=redhat.com
ENV DASHBOARD_REQUIRE_GITHUB=1
ENV DASHBOARD_REQUIRE_LOGIN=1
ENV GITHUB_APP_ID=1460951
ENV GITHUB_APP_PRIVATE_KEY_FILE=/secrets/github-app/private-key.pem

EXPOSE 5000
ENTRYPOINT ["pr-ci-dashboard"]
