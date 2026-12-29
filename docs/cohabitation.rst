Cohabitation with upstream urllib3
==================================

**You can use urllib3.future while keeping upstream urllib3 in place.**
Cohabitation gives each implementation its own namespace, so your imports
choose which one you use:

.. code-block:: python

   import urllib3         # upstream urllib3
   import urllib3_future  # urllib3.future

Niquests uses ``urllib3_future`` internally. Requests and other packages that
import ``urllib3`` continue using upstream urllib3. The fork's HTTP/2, HTTP/3,
async, and transport features remain available through ``urllib3_future``.

With urllib3.future 2.26.900 or later, you can choose upstream for one
process using the default wheel. For separate packages on disk, go to
:ref:`cohabitation-install`.

.. _cohabitation-runtime:

Use upstream for one run
------------------------

If you already have the default wheel and upstream urllib3 2.x installed,
set ``URLLIB3_NO_OVERRIDE`` **before Python starts**.

**Linux and macOS**

.. code-block:: bash

   URLLIB3_NO_OVERRIDE=1 python app.py

**Windows (new PowerShell session)**

.. code-block:: powershell

   $env:URLLIB3_NO_OVERRIDE = "1"
   try { python app.py } finally { Remove-Item Env:URLLIB3_NO_OVERRIDE }

The setting applies to this process and any children that inherit it.
Setting it inside ``app.py`` is too late. Unset the variable to resume the
default behavior. Even an empty value or ``0`` counts as set.

The startup hook skips replacement. If it has a verified copy of upstream
under ``.u3f/``, it puts that copy ahead of ``site-packages`` on ``sys.path``.
The files under ``urllib3/`` stay in place, so static tools may still see
the fork. To check which implementation your application loaded, run this
in the application or in a Python shell started with the same setting.

.. code-block:: python

   import urllib3
   print(urllib3.__version__, urllib3.__file__)

The flag cannot supply a missing upstream installation. If an older wheel
already replaced the original files, there may be no verified copy to load.
In that case ``import urllib3`` can still load the fork. See
:ref:`cohabitation-recovery` to restore upstream.

Why there are two installation modes
------------------------------------

urllib3.future is an independently maintained fork of urllib3. It preserves
the synchronous API while adding the protocol and transport capabilities
required by Niquests. The work began with an experimental upstream proposal;
the `Niquests FAQ <https://niquests.readthedocs.io/en/latest/community/faq.html#we-tried-upstream-first>`_
describes that history and the decision to continue independently.

In-place replacement is the default because we want existing integrations to
work out of the box. Niquests extends Requests, whose ecosystem includes
plugins that import urllib3 directly, exchange its response and exception
objects, or depend on its types being identical.

Since 2.26.900 the default wheel installs the fork under ``urllib3_future/``.
At Python startup, a ``.pth`` or ``.start`` file runs the hook that creates
or repairs ``urllib3/`` from that package. Before replacing upstream 2.x,
the hook saves a copy when it can verify the original files against the
installed ``RECORD``. It leaves upstream 1.x alone. If Python skips startup
hooks, only the files already on disk are available.

The `namespace rationale in the Niquests FAQ
<https://niquests.readthedocs.io/en/latest/community/faq.html#why-urllib3-future-provides-the-urllib3-namespace>`_
explains the compatibility trade-offs.

**For separate packages in every process**, choose either installation
method below. Both omit the startup hook and leave ``urllib3/`` to upstream.
Neither requires a runtime environment variable.

What separation means for your application
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Requests and Niquests can make requests independently in the same process.
Their transports have separate Python classes, however: an upstream
``urllib3`` exception or response is not the corresponding ``urllib3_future``
type. Matching names and APIs do not make these class objects identical,
which matters for ``isinstance`` checks and exception handlers. Niquests
translates supported upstream ``Retry`` and ``Timeout`` objects. Requests
extensions that exchange other transport objects with Niquests may need
adaptation.

If you maintain a Niquests extension, import its transport through Niquests:

.. code-block:: python

   from niquests.packages import urllib3

This selects the same implementation as Niquests in either installation mode.
For application code that specifically needs the fork, use
``import urllib3_future``.

Compatibility is a release requirement. The project runs the inherited test
suite, downstream suites including Requests and Niquests, and HTTP/1.1,
HTTP/2, and HTTP/3 integration tests. Applicable upstream bug fixes and
security patches are reviewed and incorporated. You can inspect the
`downstream checks <https://github.com/jawah/urllib3.future/actions/workflows/integration.yml>`_
and :doc:`changelog`. These checks provide concrete compatibility evidence;
an integration relying on private internals still needs its own validation.

.. _cohabitation-install:

Choose an installation method
-----------------------------

.. list-table:: Both methods provide the same separate namespace
   :header-rows: 1
   :widths: 25 35 40

   * - Method
     - Where it comes from
     - How your project records the choice
   * - :ref:`Source distribution <cohabitation-source>`
     - The release sdist on PyPI, built locally
     - A source-only setting and ``URLLIB3_NO_OVERRIDE=1`` during the build
   * - :ref:`Prebuilt wheel <cohabitation-wheel>`
     - The project's GitHub Pages isolation index
     - A complete ``+isolation`` version pin or a package-specific index binding

Choose one method for your environment. The source route works with releases
already on PyPI and is also suitable for distribution packagers. The wheel
route avoids building urllib3.future locally and provides an attestation you
can verify before installation.

Start with a fresh environment
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

If you only need upstream for one run, use :ref:`cohabitation-runtime`.
To switch an existing drop-in installation to permanent separation, the
simplest option is to recreate the virtual environment with your chosen
recipe. A fresh environment avoids leftover files from the previous install.

With pip, create an environment in an unused directory. On Linux or macOS:

.. code-block:: bash

   python -m venv .venv
   source .venv/bin/activate

On Windows, in PowerShell:

.. code-block:: powershell

   py -m venv .venv
   .\.venv\Scripts\Activate.ps1

uv, Poetry, and PDM can manage the project environment for you. Configure the
chosen method before the first install. Creating a virtual environment over
an existing directory does not clear its installed packages.

.. _cohabitation-source:

Option 1: build from the PyPI source distribution
-------------------------------------------------

Select the source distribution for ``urllib3-future`` and set
``URLLIB3_NO_OVERRIDE=1`` **during the build**. This produces a wheel without
the startup hook. Other dependencies can still use wheels.

The examples explicitly install upstream ``urllib3`` alongside the fork.
Add Niquests, Requests, or other application dependencies as needed.

pip
~~~

Save the following in ``requirements-cohabitation.txt``:

.. code-block:: text

   --no-binary=urllib3-future
   urllib3-future
   urllib3

On Linux or macOS, install with:

.. code-block:: bash

   URLLIB3_NO_OVERRIDE=1 \
   python -m pip install --no-cache-dir -r requirements-cohabitation.txt

On Windows, in PowerShell:

.. code-block:: powershell

   $env:URLLIB3_NO_OVERRIDE = "1"
   python -m pip install --no-cache-dir -r requirements-cohabitation.txt
   Remove-Item Env:URLLIB3_NO_OVERRIDE

``--no-cache-dir`` ensures the installation builds afresh. Keep the source-only
setting and supply the build flag in subsequent installs and upgrades,
including CI and deployment builds. Pin dependency versions according to your
project's usual policy; a version pin alone does not record the build flag.

uv
~~

Store both choices in your project's ``pyproject.toml``:

.. code-block:: toml

   [tool.uv]
   no-binary-package = ["urllib3-future"]
   extra-build-variables = { "urllib3-future" = { URLLIB3_NO_OVERRIDE = "1" } }

Then install:

.. code-block:: bash

   uv add urllib3-future urllib3

Commit ``pyproject.toml`` and ``uv.lock``. uv selects the source distribution
and supplies the build flag automatically, including when urllib3.future is
a dependency of Niquests. The same configuration works on Linux, macOS, and
Windows, with no shell environment variable needed. Use ``uv sync --locked``
to reproduce the environment.

Poetry
~~~~~~

Configure source builds for urllib3.future, then install with the build flag:

.. code-block:: bash

   poetry config --local installer.no-binary urllib3-future
   URLLIB3_NO_OVERRIDE=1 poetry add urllib3-future urllib3

Keep ``poetry.toml``, ``pyproject.toml``, and ``poetry.lock`` with the project.
Supply the environment variable whenever installing, syncing, or upgrading.
In PowerShell, set ``$env:URLLIB3_NO_OVERRIDE = "1"`` before running the Poetry
command instead of using the shell prefix above.

PDM
~~~

Add the source-build setting to ``pyproject.toml``:

.. code-block:: toml

   [tool.pdm.resolution]
   no-binary = "urllib3-future"

Then install with the build flag:

.. code-block:: bash

   URLLIB3_NO_OVERRIDE=1 pdm add urllib3-future urllib3

Keep ``pyproject.toml`` and ``pdm.lock`` with the project and supply the build
flag on subsequent installs, syncs, and upgrades. In PowerShell, set
``$env:URLLIB3_NO_OVERRIDE = "1"`` before running the PDM command.

.. _cohabitation-wheel:

Option 2: install a prebuilt alternative wheel
----------------------------------------------

The `isolation index <https://jawah.github.io/urllib3.future/isolation/>`_ lists the
available cohabitation wheels, hashes, and attestations. Each wheel is built
from the corresponding release sdist. Its ``+isolation`` version suffix records
the namespace isolation choice in installed-package listings and lockfiles; its
dependency requirements stay the same.

Choose a version listed in the index. The examples use ``2.25.900+isolation``;
use the source method if your desired release is not yet listed. This route
needs no build flag or source-only setting.

pip
~~~

Save this in ``requirements-isolation.txt``, retaining the **complete local version**:

.. code-block:: text

   --extra-index-url https://jawah.github.io/urllib3.future/isolation/simple/
   urllib3-future==2.25.900+isolation
   urllib3

Install with the same command on Linux, macOS, or Windows:

.. code-block:: bash

   python -m pip install -r requirements-isolation.txt

The exact ``+isolation`` pin preserves your choice. If that wheel is unavailable,
pip fails to resolve it. An extra index on its own, or a public-version pin
such as ``==2.25.900``, can also select the drop-in PyPI build. Retain the full
pin when adding dependencies or upgrading.

Alternatively, copy a direct wheel URL, including its ``#sha256=...`` fragment,
from the index into your requirements file. This selects the exact artifact
without configuring an extra index. Keep its hash in deployment lockfiles too.

uv
~~

Bind only urllib3.future to the isolation index in ``pyproject.toml``:

.. code-block:: toml

   [tool.uv.sources]
   urllib3-future = { index = "urllib3-future-isolation" }

   [[tool.uv.index]]
   name = "urllib3-future-isolation"
   url = "https://jawah.github.io/urllib3.future/isolation/simple/"
   explicit = true

Then install:

.. code-block:: bash

   uv add urllib3-future urllib3

Commit ``pyproject.toml`` and ``uv.lock``. The binding also covers Niquests'
dependency on urllib3.future. ``explicit = true`` keeps unrelated packages on
their usual indexes. If no compatible isolation wheel is available, resolution
fails. Reproduce the locked environment with ``uv sync --locked``.

Poetry
~~~~~~

Add an explicit source and bind urllib3.future to it:

.. code-block:: bash

   poetry source add --priority=explicit urllib3-future-isolation https://jawah.github.io/urllib3.future/isolation/simple/
   poetry add --source urllib3-future-isolation urllib3-future
   poetry add urllib3

Keep ``pyproject.toml`` and ``poetry.lock`` with the project. The explicit
dependency binds the fork to the isolation index even when Niquests also requires
it. Upstream urllib3 and other dependencies use their usual sources.

PDM
~~~

Bind the package to the isolation index in ``pyproject.toml``:

.. code-block:: toml

   [[tool.pdm.source]]
   name = "urllib3-future-isolation"
   url = "https://jawah.github.io/urllib3.future/isolation/simple/"
   include_packages = ["urllib3-future"]

Then install:

.. code-block:: bash

   pdm add urllib3-future urllib3

Keep ``pyproject.toml`` and ``pdm.lock`` with the project. The package binding
restricts urllib3.future to the isolation index, including when Niquests depends
on it.

These package-source settings belong to your application. They do not
propagate through a published library's dependency metadata.

.. _cohabitation-verify:

Verify your installation
------------------------

Save the following as ``check_cohabitation.py``.

.. code-block:: python

   import urllib3
   import urllib3_future

   print("Upstream urllib3:", urllib3.__version__, urllib3.__file__)
   print("urllib3.future:", urllib3_future.__version__, urllib3_future.__file__)

   assert not hasattr(urllib3, "AsyncPoolManager")
   assert hasattr(urllib3_future, "AsyncPoolManager")
   print("Both implementations are available in their own namespaces.")

**Default wheel** (Linux and macOS, or use the
:ref:`PowerShell example <cohabitation-runtime>` with this script)

.. code-block:: bash

   URLLIB3_NO_OVERRIDE=1 python check_cohabitation.py

**Source build or isolation wheel** (leave ``URLLIB3_NO_OVERRIDE`` unset)

.. code-block:: bash

   python check_cohabitation.py
   python -m pip check

With uv, use ``uv run --no-sync python check_cohabitation.py`` and
``uv pip check``. With Poetry or PDM, run the script through ``poetry run`` or
``pdm run``. The upstream line should identify upstream urllib3; the fork
line should identify urllib3.future. Both installation methods preserve the
library's usual ``__version__`` value, such as ``2.25.900``, for compatibility
with downstream version checks. The alternative wheel's ``+isolation`` label
appears in its distribution metadata, which you can inspect with:

.. code-block:: bash

   python -m pip show urllib3-future

If you have installed both Niquests and Requests, you can also check which
transport each selected:

.. code-block:: python

   import niquests
   import requests
   import urllib3
   import urllib3_future

   assert niquests.packages.urllib3 is urllib3_future
   assert requests.packages.urllib3 is urllib3

With either hook-free installation, uninstalling one distribution leaves the
other's files intact. Niquests still needs urllib3.future, and Requests needs
upstream urllib3 in this mode.

Keep your choice when upgrading
-------------------------------

For source builds with pip, Poetry, or PDM, retain the source-only setting and
supply ``URLLIB3_NO_OVERRIDE=1`` during installs and upgrades. With pip, add
``--upgrade`` to the demonstrated install command when updating unpinned
dependencies.

For prebuilt wheels with pip, choose a newly listed release, update the full
``==VERSION+isolation`` pin, and install from the same requirements file. With
Poetry or PDM, retain the package-source binding when updating your lockfile.

With uv, either method uses:

.. code-block:: bash

   uv lock --upgrade-package urllib3-future
   uv sync --locked

The configured build settings or index binding stay in place. Keep the same
configuration in local development, CI, and deployment. If an isolation release is
temporarily unavailable, retain your current lock or choose a source build
in a fresh environment.

.. _cohabitation-recovery:

Restore upstream after an upgrade or uninstall
----------------------------------------------

Older wheels shipped files under ``urllib3/`` directly. An upgrade can remove
those files before the new hook has a chance to save upstream. This can
also leave an existing urllib3 1.x installation incomplete.

**If the one-run setting still loads the fork**, reinstall upstream once
so the hook can save a verified copy. Keep urllib3.future installed.
Replace ``2.8.1`` with the upstream version your project requires.

.. code-block:: bash

   python -m pip install --force-reinstall --no-deps "urllib3==2.8.1"

Then :ref:`verify the imports <cohabitation-verify>` in a new process.

**If you want to remove the fork**, uninstall ``urllib3-future`` and start
Python once with site processing enabled.

.. code-block:: bash

   python -m pip uninstall urllib3-future
   python -c "import urllib3; print(urllib3.__version__, urllib3.__file__)"

The installer removes the bootstrap and can also remove dependencies needed
by the generated ``urllib3/``. To restore upstream without those dependencies,
the default wheel includes three inactive files. Only after the bootstrap
has saved a verified copy of upstream 2.x and successfully replaced it does
it rename them in ``site-packages``.

.. list-table::
   :header-rows: 1

   * - Name in the wheel
     - Active name
   * - ``_urllib3_future_cleanup.noop-py``
     - ``_urllib3_future_cleanup.py``
   * - ``urllib3_future_cleanup.noop-pth``
     - ``urllib3_future_cleanup.pth``
   * - ``urllib3_future_cleanup.noop-start``
     - ``urllib3_future_cleanup.start``

Before replacing upstream, the bootstrap verifies the cleanup files against
their inactive names in the wheel's ``RECORD``. Both hooks support SHA-256,
SHA-384 and SHA-512, even within the same ``RECORD``. The active names
are outside both distributions' ``RECORD`` files, so they survive uninstall.
On the next startup the hook checks that the fork is gone
and the same upstream release is still installed. It verifies the backup,
restores shared files and removes unchanged modules added by the fork.
It then removes both startup entries. The Python module and its bytecode
are removed at normal interpreter exit so other interpreters can finish
starting. A forced exit can leave the inactive module behind. Saved upstream
copies in ``.u3f/`` remain available to processes already using them.

If the backup is unavailable, the package was modified, the directory is
read-only or Python skips the startup hooks, reinstall the desired upstream
version as above. To avoid replacement entirely, use
:ref:`a build without the hook <cohabitation-install>`.

Verify a wheel's provenance
---------------------------

Each published isolation wheel is covered by the same ``multiple.intoto.jsonl``
SLSA provenance file as the regular wheel and source distribution. The isolation
index links to this file on the matching GitHub release.

To verify before installing, download the wheel from the index and the linked
``multiple.intoto.jsonl`` file. With the `GitHub CLI <https://cli.github.com/>`_,
use the matching release tag (without ``+isolation``):

.. code-block:: bash

   gh attestation verify urllib3_future-2.25.900+isolation-py3-none-any.whl \
     --bundle multiple.intoto.jsonl \
     --repo jawah/urllib3.future \
     --source-ref refs/tags/2.25.900 \
     --signer-workflow slsa-framework/slsa-github-generator/.github/workflows/generator_generic_slsa3.yml \
     --predicate-type https://slsa.dev/provenance/v0.2

On PowerShell, enter the command on one line or use backticks for line
continuation. To require a specific source commit, add
``--source-digest <expected-commit-sha>``. After successful verification,
install the downloaded wheel:

.. code-block:: bash

   python -m pip install ./urllib3_future-2.25.900+isolation-py3-none-any.whl urllib3

Retain the same ``+isolation`` pin in project requirements for subsequent installs.
pip and uv do not verify attestations automatically. Index hashes check the
downloaded bytes; verifying the attestation also checks their provenance
against the repository and release you selected, and the trusted SLSA generator.
