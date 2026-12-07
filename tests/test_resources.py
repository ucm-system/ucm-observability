# -*- coding: utf-8 -*-
"""DT 测试: ucmobs.resources (资源定位 / compose 默认值 / 模板)."""

import os

import pytest

from ucmobs import resources


def test_resource_dir_points_to_prometheus_grafana():
    assert os.path.basename(resources.resource_dir()) == "prometheus_grafana"
    assert os.path.isdir(resources.DASHBOARDS_DIR)


def test_all_resource_files_exist():
    for path in (resources.PROMETHEUS_YML, resources.COMPOSE_YML,
                 resources.DATASOURCE_YML, resources.PROVIDER_YML):
        assert os.path.isfile(path), path


def test_compose_template_has_both_services():
    compose = resources.load_compose_template()
    services = compose["services"]
    assert "prometheus" in services and "grafana" in services
    assert "prometheus.yml" in str(services["prometheus"]["volumes"])


def test_compose_defaults():
    defaults = resources.compose_defaults()
    assert defaults["prometheus_image"] == "prom/prometheus:latest"
    assert defaults["prometheus_port"] == 9090
    assert defaults["grafana_image"] == "grafana/grafana:latest"
    assert defaults["grafana_port"] == 3000


def test_prometheus_template_has_global_and_scrapes():
    data = resources.load_prometheus_template()
    assert "global" in data
    assert "scrape_configs" in data
    assert data["global"]["scrape_interval"] == "5s"


def test_host_port_variants():
    assert resources._host_port(["9090:9090"]) == 9090
    assert resources._host_port(["127.0.0.1:9091:9090"]) == 9091
    assert resources._host_port([{"published": 9092}]) == 9092
    assert resources._host_port(["abc"]) == 0
    assert resources._host_port(None) == 0
