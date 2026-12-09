from setuptools import setup, find_packages
import os

setup(
    name="jarvis",
    version="3.0.0",
    description="J.A.R.V.I.S. — Autonomous Personal Assistant",
    py_modules=["jarvis"],          
    packages=find_packages(),
    python_requires=">=3.10",
    install_requires=[
        "httpx>=0.26.0",
        "pywebview>=5.0.0",
        "proxy_tools>=0.1.0",
        "pyyaml>=6.0",
        "Pillow",
    ],
    entry_points={
        "console_scripts": [
            "jarvis=jarvis:main",
        ],
    },
)