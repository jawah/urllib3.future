FROM python:3.7.2-alpine3.7

RUN apk add build-base libffi-dev linux-headers \
    && wget --no-check-certificate -O /etc/ssl/cert.pem https://curl.se/ca/cacert.pem

WORKDIR /app

RUN pip install --upgrade pip setuptools
RUN pip install nox

ENV TRAEFIK_HTTPBIN_ENABLE=false
ENV CI=true
ENV TERM=xterm-256color

COPY ./src/urllib3 src/urllib3/
COPY ./test test/
COPY ./dummyserver dummyserver/
COPY ./ci ci/

COPY noxfile.py LICENSE.txt pyproject.toml README.md dev-requirements.txt mypy-requirements.txt ./
COPY hatch_build.py _urllib3_future_bootstrap.py urllib3_future.pth urllib3_future.start \
    _urllib3_future_cleanup.noop-py urllib3_future_cleanup.noop-pth urllib3_future_cleanup.noop-start ./

CMD nox -s test-3.7
