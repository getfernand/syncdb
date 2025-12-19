#!/usr/bin/bash

# It needs python -m pip install --user --upgrade setuptools wheel twine
VERSION=$(python -c "from src import __version__; print(__version__)")

rm -rf src/__pycache__

python -m build

# First, we push to Git with the new tag version
git add --all
git commit -a
git push origin master
git tag $VERSION
git push origin $VERSION

python -m twine upload dist/*
echo "Done"
