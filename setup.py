from setuptools import setup, find_packages

setup(
    name="copify",
    version="1.0.0",
    packages=find_packages(),
    entry_points={
        "console_scripts": [
            "copify=copify_cli.manager:main",
        ],
    },
    python_requires=">=3.12",
)