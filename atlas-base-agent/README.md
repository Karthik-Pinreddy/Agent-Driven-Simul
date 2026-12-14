# atlas-base-agent

This is the main repository for the Atlas Base Agent project.

## Contacts

* Operations and Maintenance Team: [@chathpe-support](https://github.hpe.com/orgs/DataOffice/teams/chathpe-support/members)
* Development Team: [@atlas](https://github.hpe.com/orgs/DataOffice/teams/atlas/members)
* SharePoint: [Gen AI: ChatHPE - Home](https://hpe.sharepoint.com/teams/ChatHPE/SitePages/GenAI%20ChatHPE.aspx)
* Support Email Address: [Support Email](chathpe-support@hpe.com)

## Project Management

The [issue tracker](https://github.hpe.com/DataOffice/atlas-base-agent/issues) in this
repository is the centralized hub for support and development of the **project as a whole**.

A set of issue [labels](https://github.hpe.com/DataOffice/atlas-base-agent/labels) have been configured to help organize the issue tracker. Their usage is highly encouraged for efficient management of project issues and their resolutions.

**Note:** Bug-fixes and development specific to each **individual Atlas software component** is tracked in their own respective [repositories](#related-repositories). These can be then referenced in issues tracked in this repository if necessary.

## Directory Layout

The **root directory** in this repository adheres to the following layout:

| File/Directory | Description |
|:---------------|:------------|
| `docs/` | In-depth documentation of the base agent and guidelines. |
| `environments/` | Infrastructure environment files. |
| `*agent/` | Contains the executor and other files that make up the agent. |
| `README.md` | General high-level (summary) information for the repository (this file). |

Any of the sub-directories mentioned above may contain additional `README.md` files if necessary.

## Related Repositories

The Atlas project is composed of multiple agentic components orchestrated using Azure Container Apps.

A complete list of repositories for all current DSP software components can be found [here](https://github.hpe.com/orgs/DataOffice/repositories?q=atlas-&sort=name&type=all).
