"""Keep retired host modules and web assets out of incremental wheels."""

from tempfile import TemporaryDirectory

from setuptools import setup


with TemporaryDirectory(prefix="efc-arena-") as build_base:
    setup(options={"build": {"build_base": build_base}})
