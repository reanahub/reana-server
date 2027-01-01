<!-- markdownlint-disable MD013 -->
<!-- markdownlint-disable MD024 -->

# Changelog

## [0.9.5](https://github.com/reanahub/reana-server/compare/0.9.4...0.9.5) (2027-01-01)


### ⚠ BREAKING CHANGES

* **auth:** Upgrade the REANA cluster, UI and clients together for OIDC; clients using legacy REANA access tokens cannot authenticate. Configure REANA_AUTH_ISSUER, the required token audiences and role, and REANA_SECRET_KEY, with Redis and web-client credentials for browser login. Link existing accounts with reana-admin link-user-identity or explicitly enable trusted email linking, recreate legacy GitLab webhooks with delegated secrets and sign in again after upgrading. Replace Invenio launch commands with flask run or reana_server.wsgi:application.
* **validation:** POST /api/workflows now accepts a multipart specification bundle instead of a client-serialized reana_specification JSON body. Replacement restarts now upload a raw reana.yaml to the dedicated /restart endpoint. New clients require a server that advertises the workflow-specification-bundles-v1 capability.

### Build

* **docker:** pin setuptools 70 ([#724](https://github.com/reanahub/reana-server/issues/724)) ([bd3d24a](https://github.com/reanahub/reana-server/commit/bd3d24a5a5768d6ba9ef4aa9b2d31d8c91ce4a9c))
* **docker:** pin setuptools 70 ([#724](https://github.com/reanahub/reana-server/issues/724)) ([26f511e](https://github.com/reanahub/reana-server/commit/26f511ed9795f851e46cb0ecdf3085ec12eff71c))
* **python:** bump uWSGI packages ([#778](https://github.com/reanahub/reana-server/issues/778)) ([9a583c2](https://github.com/reanahub/reana-server/commit/9a583c27a8f4d6ca70f521c88fead54f505f6833))
* **python:** declare licence without deprecated classifier ([#873](https://github.com/reanahub/reana-server/issues/873)) ([7bcd97f](https://github.com/reanahub/reana-server/commit/7bcd97fd4c6bf83bb5fd8d4ac92456adf7e776c9))
* **python:** fix "package would be ignored" warnings ([#876](https://github.com/reanahub/reana-server/issues/876)) ([7f56e48](https://github.com/reanahub/reana-server/commit/7f56e48cfe4e9590f086cb69d1d7f4dd0dd4758e))
* **python:** pin flask-security-invenio and invenio-accounts ([#762](https://github.com/reanahub/reana-server/issues/762)) ([ce0a905](https://github.com/reanahub/reana-server/commit/ce0a90516e3b07e52bac672220dc169ed09caa1f))
* **python:** pin setuptools below 81 ([#761](https://github.com/reanahub/reana-server/issues/761)) ([8059515](https://github.com/reanahub/reana-server/commit/80595156802985af884933e64c73d2886ac30ea2))
* **python:** require Python 3.12 or later ([#899](https://github.com/reanahub/reana-server/issues/899)) ([e25e68a](https://github.com/reanahub/reana-server/commit/e25e68a3bc3cb96424c17065d9fe7ad6ccb7ac10))
* **python:** upgrade to Flask 3.x ([#771](https://github.com/reanahub/reana-server/issues/771)) ([429f279](https://github.com/reanahub/reana-server/commit/429f27928e8ed0853411a3388cb686210a5c27d8))
* **python:** upgrade to yadage 0.21.2 ([#844](https://github.com/reanahub/reana-server/issues/844)) ([a653f91](https://github.com/reanahub/reana-server/commit/a653f9166b29853988e9240948831eee6776eeac))
* **python:** use Yadage pins from reana-commons ([#848](https://github.com/reanahub/reana-server/issues/848)) ([cc9fb28](https://github.com/reanahub/reana-server/commit/cc9fb28c214e2a5294ad159dea0a4daa011b4c7c))


### Features

* **admin:** find interactive sessions by reana.io labels ([#898](https://github.com/reanahub/reana-server/issues/898)) ([a1bd087](https://github.com/reanahub/reana-server/commit/a1bd087b7aebfc26de07cc511c218f090c790a91))
* **auth:** advertise CLI login callback port ([#827](https://github.com/reanahub/reana-server/issues/827)) ([4668acb](https://github.com/reanahub/reana-server/commit/4668acbe42013575a74077cebaba1a5eb31dcd53))
* **auth:** record when users were last active ([#859](https://github.com/reanahub/reana-server/issues/859)) ([89e92da](https://github.com/reanahub/reana-server/commit/89e92dab524f976490a58f6069c3029b74d7780a)), refs [#857](https://github.com/reanahub/reana-server/issues/857)
* **auth:** replace Invenio with OIDC and JWT authentication ([#789](https://github.com/reanahub/reana-server/issues/789)) ([f81334f](https://github.com/reanahub/reana-server/commit/f81334fa0b4f034599d55e8add48c832a4f6b76c))
* **config:** add EOSC EU Node AAI SSO login method ([#750](https://github.com/reanahub/reana-server/issues/750)) ([bed1ffa](https://github.com/reanahub/reana-server/commit/bed1ffa50d326076d243a25531f093cb7539d7fd))
* **config:** allow automatic access token issuance ([#762](https://github.com/reanahub/reana-server/issues/762)) ([ce6fb3a](https://github.com/reanahub/reana-server/commit/ce6fb3a4150f89cb07bee96b7c5542ef483fc586))
* **config:** allow custom session lifetime ([#765](https://github.com/reanahub/reana-server/issues/765)) ([05d7ba6](https://github.com/reanahub/reana-server/commit/05d7ba6a2266d8d3517fca93520f9a3f742e0619))
* **config:** authenticate to Redis cache as a named user ([#782](https://github.com/reanahub/reana-server/issues/782)) ([7642b16](https://github.com/reanahub/reana-server/commit/7642b1613ea4e67a06ab6c7d714df2260313ace7))
* **config:** make number of threads configurable for Dask ([#719](https://github.com/reanahub/reana-server/issues/719)) ([5b82925](https://github.com/reanahub/reana-server/commit/5b8292541b10126823da8a288dbc3e87591724c0))
* **config:** restrict CORS and add HTTP security headers ([#766](https://github.com/reanahub/reana-server/issues/766)) ([52ba332](https://github.com/reanahub/reana-server/commit/52ba33269e761f83ad3178ff369ed5746e582838))
* **reana-admin:** add user and workflow stats to status report ([#858](https://github.com/reanahub/reana-server/issues/858)) ([de3095e](https://github.com/reanahub/reana-server/commit/de3095e31b19583277768a9d3c6881f1e21afc6e))
* **rest:** add gitlab_host to info endpoint ([#740](https://github.com/reanahub/reana-server/issues/740)) ([db12634](https://github.com/reanahub/reana-server/commit/db126347293fae4cf77ffeb9ca9f7c0d4eabf844))
* **rest:** add K8s resource requests & limits to info endpoint ([#724](https://github.com/reanahub/reana-server/issues/724)) ([bd3d24a](https://github.com/reanahub/reana-server/commit/bd3d24a5a5768d6ba9ef4aa9b2d31d8c91ce4a9c))
* **rest:** add K8s resource requests & limits to info endpoint ([#724](https://github.com/reanahub/reana-server/issues/724)) ([ee2820e](https://github.com/reanahub/reana-server/commit/ee2820e3ac0c1c0263e9d119645a2c0b59fd3e1e))
* **rest:** add quota management endpoint ([#748](https://github.com/reanahub/reana-server/issues/748)) ([37fe2b9](https://github.com/reanahub/reana-server/commit/37fe2b9a8f5ae63218265e779cb48d2087e74e53))
* **rest:** add quota period endpoints ([#768](https://github.com/reanahub/reana-server/issues/768)) ([c0dccf9](https://github.com/reanahub/reana-server/commit/c0dccf9b1ece2b205cd5b28e516dc9d537747c3a))
* **rest:** add token revocation management endpoint ([#777](https://github.com/reanahub/reana-server/issues/777)) ([c1494fe](https://github.com/reanahub/reana-server/commit/c1494fed3c118f6851eb169623724b77aabb5d48)), refs [#776](https://github.com/reanahub/reana-server/issues/776)
* **rest:** reload workspace sources on restart ([#855](https://github.com/reanahub/reana-server/issues/855)) ([9dee732](https://github.com/reanahub/reana-server/commit/9dee732a48ce391a50f871b06281f8fa566a2d55))
* **rest:** surface info on minimum Kubernetes job user ID ([#779](https://github.com/reanahub/reana-server/issues/779)) ([94f0c6f](https://github.com/reanahub/reana-server/commit/94f0c6f6cfc23c62e9fec2344b32933feebe57a7))
* **scheduler:** cap concurrent workflows per compute backend ([#780](https://github.com/reanahub/reana-server/issues/780)) ([d06ab35](https://github.com/reanahub/reana-server/commit/d06ab35e96d11427062926188d5d18260c06a936))
* **scripts:** use clear headings and highlight errors ([#878](https://github.com/reanahub/reana-server/issues/878)) ([ecdc27f](https://github.com/reanahub/reana-server/commit/ecdc27fe6aaa40392c3a5852a57745dd8b3d4603))
* **validation:** add workflow image vetting ([#739](https://github.com/reanahub/reana-server/issues/739)) ([32d7491](https://github.com/reanahub/reana-server/commit/32d7491ed130cb254e2304970318c168b176edb3))
* **validation:** validate workflow specifications on server ([#794](https://github.com/reanahub/reana-server/issues/794)) ([a85f7a7](https://github.com/reanahub/reana-server/commit/a85f7a7e739d7e86da2dff5c6da1f82020ccc177))


### Bug fixes

* **admin:** check inactivity of sessions with custom prefixes ([#898](https://github.com/reanahub/reana-server/issues/898)) ([a6a3b55](https://github.com/reanahub/reana-server/commit/a6a3b55191184b6f749de1dba0994253c9c67b08))
* **auth:** avoid shared-address lockouts during browser login ([#820](https://github.com/reanahub/reana-server/issues/820)) ([8e90082](https://github.com/reanahub/reana-server/commit/8e90082d1e5296ce9010214964b73b531c13f40a)), refs [#811](https://github.com/reanahub/reana-server/issues/811)
* **auth:** close email enumeration on /api/login in SSO mode ([#782](https://github.com/reanahub/reana-server/issues/782)) ([db21167](https://github.com/reanahub/reana-server/commit/db21167110f6f089d12a85ecc28f515939a0b0a1))
* **auth:** ignore letter case when linking accounts by email ([#879](https://github.com/reanahub/reana-server/issues/879)) ([e39798c](https://github.com/reanahub/reana-server/commit/e39798c8036dc4ae83afc667ec4db3722f9d75b6)), refs [#866](https://github.com/reanahub/reana-server/issues/866)
* **config:** disable local accounts when SSO is configured ([#782](https://github.com/reanahub/reana-server/issues/782)) ([0b9ea85](https://github.com/reanahub/reana-server/commit/0b9ea856387920c1a64bb50794c5da81367b6f69))
* **config:** enable Keycloak userinfo endpoint ([#787](https://github.com/reanahub/reana-server/issues/787)) ([99b6ef7](https://github.com/reanahub/reana-server/commit/99b6ef7cf55af0c1e4da95b3adaf513041d3d54c)), refs [#786](https://github.com/reanahub/reana-server/issues/786)
* **config:** encode redis credentials in cache uri ([#782](https://github.com/reanahub/reana-server/issues/782)) ([41f6d5e](https://github.com/reanahub/reana-server/commit/41f6d5e345d7fd9a119f19c6c93c7d8af1e41afd))
* **config:** rate-limit account and admin-email endpoints ([#782](https://github.com/reanahub/reana-server/issues/782)) ([dd5e235](https://github.com/reanahub/reana-server/commit/dd5e23572a3ea57ab0216b07d0883abbcf28e733))
* **config:** refuse auto-token policy without SSO ([#782](https://github.com/reanahub/reana-server/issues/782)) ([a28c745](https://github.com/reanahub/reana-server/commit/a28c745910f6bb5830a517f26b25eec106eb3435))
* **config:** refuse running with an unset SECRET_KEY ([#782](https://github.com/reanahub/reana-server/issues/782)) ([bbbe79a](https://github.com/reanahub/reana-server/commit/bbbe79a641a71f62d5c7159db24e426886227112))
* **config:** relax default rate limit for running workflows ([#869](https://github.com/reanahub/reana-server/issues/869)) ([76f8eff](https://github.com/reanahub/reana-server/commit/76f8effd83563a887df705360e0990cd4dd9d831))
* **config:** set localhost default value for REANA_HOSTNAME ([#717](https://github.com/reanahub/reana-server/issues/717)) ([a24c810](https://github.com/reanahub/reana-server/commit/a24c810f018e5fd925d9ad01ce986537adad7ee8))
* **config:** share rate-limit counters across server processes ([#843](https://github.com/reanahub/reana-server/issues/843)) ([9dd4ba1](https://github.com/reanahub/reana-server/commit/9dd4ba1d3f5b64dfd6d1aee1abc32945d62ca019)), refs [#830](https://github.com/reanahub/reana-server/issues/830)
* **config:** stop sending deprecated X-XSS-Protection header ([#814](https://github.com/reanahub/reana-server/issues/814)) ([c88f3f3](https://github.com/reanahub/reana-server/commit/c88f3f304dbd5fab058d3e9abcc99a28c9c49b42))
* **config:** use a list for CSP default-src ([#791](https://github.com/reanahub/reana-server/issues/791)) ([1ab1805](https://github.com/reanahub/reana-server/commit/1ab1805112429c4eb38abe063dc465c02663e303)), refs [#790](https://github.com/reanahub/reana-server/issues/790)
* **config:** use glob for egg-info in flake8 exclude ([#731](https://github.com/reanahub/reana-server/issues/731)) ([e618634](https://github.com/reanahub/reana-server/commit/e6186340bbe6d0302631443907f85c0fc2ab6a18))
* **dask:** ensure workflows have a Dask service row ([#767](https://github.com/reanahub/reana-server/issues/767)) ([de4aa11](https://github.com/reanahub/reana-server/commit/de4aa1185f329f5d6cf0249cab75d6fb77cedf48))
* **docker:** start uWSGI with bundled default configuration ([#903](https://github.com/reanahub/reana-server/issues/903)) ([9f4c7fe](https://github.com/reanahub/reana-server/commit/9f4c7fe620d5bb12e728d1fabcb46656d56f93e9))
* **factory:** initialise workspace umask ([#796](https://github.com/reanahub/reana-server/issues/796)) ([ff461d8](https://github.com/reanahub/reana-server/commit/ff461d8c8514073c85f56142aed84dc968771974))
* **git:** update .gitignore to exclude modules directory ([#781](https://github.com/reanahub/reana-server/issues/781)) ([c75b480](https://github.com/reanahub/reana-server/commit/c75b4800631b15bed6fd819a966dc952dacbaf90))
* **launch:** support Unicode file names in remote archives ([#826](https://github.com/reanahub/reana-server/issues/826)) ([b8cf322](https://github.com/reanahub/reana-server/commit/b8cf3225471f35b69e0bacf9fd608a22bd3287c5)), refs [#825](https://github.com/reanahub/reana-server/issues/825)
* **reana-admin:** list succeeded pods in status report ([#852](https://github.com/reanahub/reana-server/issues/852)) ([99cc72c](https://github.com/reanahub/reana-server/commit/99cc72c2e41c405d01a268946e18dfd27b45d3f4)), refs [#851](https://github.com/reanahub/reana-server/issues/851)
* **reana-admin:** run status-report in an application context ([#850](https://github.com/reanahub/reana-server/issues/850)) ([8e35ae4](https://github.com/reanahub/reana-server/commit/8e35ae4df0f0e6a1a5555847bdde1b4c1414b5b2)), refs [#849](https://github.com/reanahub/reana-server/issues/849)
* **rest:** accept only JSON booleans as workflow deletion options ([#887](https://github.com/reanahub/reana-server/issues/887)) ([9411356](https://github.com/reanahub/reana-server/commit/9411356845378789513c9ac19631a1f5ecd0f0a9))
* **rest:** accept only true or false for the brief diff option ([#889](https://github.com/reanahub/reana-server/issues/889)) ([cb8ddbe](https://github.com/reanahub/reana-server/commit/cb8ddbe88974373e1a329dfc82e4bd97b09cfa53))
* **rest:** add gitlab_host schema definition to info endpoint ([#759](https://github.com/reanahub/reana-server/issues/759)) ([464437d](https://github.com/reanahub/reana-server/commit/464437d1e324a464d31a598c1845ea3bdcbd1c7c))
* **rest:** allow same-origin embedding of PDF previews ([#814](https://github.com/reanahub/reana-server/issues/814)) ([774f57a](https://github.com/reanahub/reana-server/commit/774f57ab23006dc2c9876ac141527e999ad158a2))
* **rest:** cap JSON workflow-creation request bodies ([#819](https://github.com/reanahub/reana-server/issues/819)) ([cbc89b9](https://github.com/reanahub/reana-server/commit/cbc89b9504c75f67597134164626707476ce3fa2)), refs [#799](https://github.com/reanahub/reana-server/issues/799)
* **rest:** count workflow starts separately in slow rate limit ([#837](https://github.com/reanahub/reana-server/issues/837)) ([bd58295](https://github.com/reanahub/reana-server/commit/bd58295cd9d47dce3d9499cf73ff7a0b1134fa91)), refs [#833](https://github.com/reanahub/reana-server/issues/833)
* **rest:** default to five context lines in workflow diffs ([#888](https://github.com/reanahub/reana-server/issues/888)) ([4ef6422](https://github.com/reanahub/reana-server/commit/4ef6422bc913c32abff5e28b1a6e4f9e1e2de11e))
* **rest:** describe workflow tests and workspace ([#897](https://github.com/reanahub/reana-server/issues/897)) ([9ba1017](https://github.com/reanahub/reana-server/commit/9ba1017f55afc500adb307082548c47d0abe4f0d)), refs [#896](https://github.com/reanahub/reana-server/issues/896)
* **rest:** document and test invalid-argument responses ([#823](https://github.com/reanahub/reana-server/issues/823)) ([659f861](https://github.com/reanahub/reana-server/commit/659f86166d02c1f039036816f4a0999cffe95a33)), refs [#798](https://github.com/reanahub/reana-server/issues/798)
* **rest:** fix non-JSON errors when opening interactive sessions ([#738](https://github.com/reanahub/reana-server/issues/738)) ([3248aec](https://github.com/reanahub/reana-server/commit/3248aec408fbef148fcc4267c4378fca66575b26))
* **rest:** handle special characters in workspace file names ([#870](https://github.com/reanahub/reana-server/issues/870)) ([5e8a701](https://github.com/reanahub/reana-server/commit/5e8a70156687a299f4bdcdd8682f1756a0323664))
* **rest:** hide HTCondor file-transfer directories ([#810](https://github.com/reanahub/reana-server/issues/810)) ([a06651b](https://github.com/reanahub/reana-server/commit/a06651b073ecf0f2662e4d421850f7c7e8bb34cc))
* **rest:** ignore expired shares in the shared-with-you list ([#839](https://github.com/reanahub/reana-server/issues/839)) ([866aa0a](https://github.com/reanahub/reana-server/commit/866aa0aa4fa9a7dab7f5638ba22a4307430683d8))
* **rest:** keep disk usage accurate when creating workflows ([#900](https://github.com/reanahub/reana-server/issues/900)) ([e9a1c7b](https://github.com/reanahub/reana-server/commit/e9a1c7bee452ae1444e5ce170b5339d4d0faf681))
* **rest:** keep running workflows after failed restart requests ([#900](https://github.com/reanahub/reana-server/issues/900)) ([d025e54](https://github.com/reanahub/reana-server/commit/d025e5404504961d82b727d4a4a5c6546a58968e))
* **rest:** keep runs created during workflow deletion ([#901](https://github.com/reanahub/reana-server/issues/901)) ([cc26e01](https://github.com/reanahub/reana-server/commit/cc26e0136922a02947251898c58a90d3bf8bd08b))
* **rest:** read /launch parameters from JSON body ([#783](https://github.com/reanahub/reana-server/issues/783)) ([35242ba](https://github.com/reanahub/reana-server/commit/35242ba712475d99aaa5ed443338978fe8bf634b))
* **rest:** read prune input and output flags from query string ([#834](https://github.com/reanahub/reana-server/issues/834)) ([bed8585](https://github.com/reanahub/reana-server/commit/bed8585718406d62c92a53cc8becb928e7544e5b)), refs [#829](https://github.com/reanahub/reana-server/issues/829)
* **rest:** refuse to open sessions on workflows being modified ([#901](https://github.com/reanahub/reana-server/issues/901)) ([ce9616f](https://github.com/reanahub/reana-server/commit/ce9616f283e37f41ac9797b4a16bc67041d1d6f0))
* **rest:** refuse to queue workflows deleted meanwhile ([#900](https://github.com/reanahub/reana-server/issues/900)) ([76a31b6](https://github.com/reanahub/reana-server/commit/76a31b6725aac7cf68a2757bc3bc2ee430242ad5))
* **rest:** refuse to restart workflows deleted meanwhile ([#901](https://github.com/reanahub/reana-server/issues/901)) ([c7c5864](https://github.com/reanahub/reana-server/commit/c7c5864ee1d125d007a41de5f69a35ed901fce53))
* **rest:** reject or shorten overlong workflow names ([#824](https://github.com/reanahub/reana-server/issues/824)) ([4d3e85e](https://github.com/reanahub/reana-server/commit/4d3e85edf82f17c47b5314b5298690139a8b8188)), refs [#804](https://github.com/reanahub/reana-server/issues/804)
* **rest:** report when workspace comparisons are incomplete ([#893](https://github.com/reanahub/reana-server/issues/893)) ([9813ceb](https://github.com/reanahub/reana-server/commit/9813ceb4171c11edf818847dec2e3f7621fd43ed))
* **rest:** restrict remote sources for workflow launches ([#871](https://github.com/reanahub/reana-server/issues/871)) ([d3267f8](https://github.com/reanahub/reana-server/commit/d3267f8c889e8939fafea569176aaa747e6d067a))
* **rest:** return cluster info booleans and numbers as JSON types ([#882](https://github.com/reanahub/reana-server/issues/882)) ([5124f02](https://github.com/reanahub/reana-server/commit/5124f0260dc8549692c580613bc56e0e474a67b1)), refs [#863](https://github.com/reanahub/reana-server/issues/863)
* **rest:** return unset full names as `null` ([#885](https://github.com/reanahub/reana-server/issues/885)) ([8f5a84b](https://github.com/reanahub/reana-server/commit/8f5a84bba06884030ec2993b5d248984506fe068)), refs [#861](https://github.com/reanahub/reana-server/issues/861)
* **rest:** return workflow diffs as structured JSON ([#891](https://github.com/reanahub/reana-server/issues/891)) ([b6b1e29](https://github.com/reanahub/reana-server/commit/b6b1e294b878f5a07c1b4e147a48a6bc25018edf))
* **rest:** return workflow logs as structured JSON ([#895](https://github.com/reanahub/reana-server/issues/895)) ([60d57e8](https://github.com/reanahub/reana-server/commit/60d57e8c4e781b413e7bc7ddd306e961ba3de655))
* **rest:** return workflow status without job logs ([#890](https://github.com/reanahub/reana-server/issues/890)) ([b16ebe7](https://github.com/reanahub/reana-server/commit/b16ebe73d50e7bfcaf7e5cf220763c179c0e86f4))
* **rest:** sandbox workspace HTML files to allow their scripts ([#816](https://github.com/reanahub/reana-server/issues/816)) ([a41f1dd](https://github.com/reanahub/reana-server/commit/a41f1ddc5190b774e5d81d445fa7f0beaf888a62))
* **rest:** start workflows only through the start endpoint ([#886](https://github.com/reanahub/reana-server/issues/886)) ([e4420bc](https://github.com/reanahub/reana-server/commit/e4420bcfe63587008ff418d5bcec928acfe8f0da)), refs [#864](https://github.com/reanahub/reana-server/issues/864)
* **rest:** sync workspace listing error docs ([#769](https://github.com/reanahub/reana-server/issues/769)) ([f8e8916](https://github.com/reanahub/reana-server/commit/f8e8916297f1230ff975a1e3f3eb31b2532a2992))
* **rest:** tidy up user, secret and login response fields ([#885](https://github.com/reanahub/reana-server/issues/885)) ([53cba54](https://github.com/reanahub/reana-server/commit/53cba5431140599a8b371fcb2dc451f5012ce130)), refs [#861](https://github.com/reanahub/reana-server/issues/861)
* **rest:** update disk quota usage after pruning a workspace ([#838](https://github.com/reanahub/reana-server/issues/838)) ([5167644](https://github.com/reanahub/reana-server/commit/51676441e45dfb3cd5acfac6ebf8e0f4fa2a4f0f)), refs [#835](https://github.com/reanahub/reana-server/issues/835)
* **scheduler:** serialise workflow starts with deletions ([#901](https://github.com/reanahub/reana-server/issues/901)) ([27a8ed4](https://github.com/reanahub/reana-server/commit/27a8ed4ffadb747dc12f70f3558f64ed17f8c942))
* **status:** use Raw fields in ClusterHealthSchema dict values ([#773](https://github.com/reanahub/reana-server/issues/773)) ([2914e2e](https://github.com/reanahub/reana-server/commit/2914e2ebdcf84b642b7a0471186863bab5485612))
* **workspace:** preserve shared workspace permissions ([#802](https://github.com/reanahub/reana-server/issues/802)) ([a54f53f](https://github.com/reanahub/reana-server/commit/a54f53f0a190ce20d59ec59ab62bd2d69f850150)), refs [#801](https://github.com/reanahub/reana-server/issues/801)


### Code refactoring

* **admin:** replace deprecated datetime.utcnow() ([#772](https://github.com/reanahub/reana-server/issues/772)) ([2a89661](https://github.com/reanahub/reana-server/commit/2a89661c16832255d020a9e8d474698feadb73dc))
* **admin:** replace dynamic subquery with explicit join ([#772](https://github.com/reanahub/reana-server/issues/772)) ([b06de62](https://github.com/reanahub/reana-server/commit/b06de6238a5226f51586db1bfca1eae0bdeac272))
* **pytest:** drop pytest-reana for reana-commons[tests] ([#775](https://github.com/reanahub/reana-server/issues/775)) ([f4b2cc8](https://github.com/reanahub/reana-server/commit/f4b2cc8f6d0c3637794374d971369f7fe873197c))
* **reana-admin:** harmonise `user-uuid` runtime pod label ([#754](https://github.com/reanahub/reana-server/issues/754)) ([5ae23c1](https://github.com/reanahub/reana-server/commit/5ae23c12086b17bb50414d8d22f40e7c639966cf))


### Code style

* **python:** adapt code base to the new black version ([#759](https://github.com/reanahub/reana-server/issues/759)) ([6c9e55e](https://github.com/reanahub/reana-server/commit/6c9e55ebddfb461f7bfe4123ecf2d52916655b4c))


### Test suite

* **validation:** require Snakemake default in allowlist ([#785](https://github.com/reanahub/reana-server/issues/785)) ([a4ae159](https://github.com/reanahub/reana-server/commit/a4ae1591393572ea1315c039e5bc3391e0ccc814))


### Continuous integration

* **actions:** upgrade GitHub actions to latest versions ([#875](https://github.com/reanahub/reana-server/issues/875)) ([7970d73](https://github.com/reanahub/reana-server/commit/7970d73df08d37007411f894a196e66b9a180e6b))
* **commitlint:** fix local running of commit linter on macOS ([#736](https://github.com/reanahub/reana-server/issues/736)) ([40b5356](https://github.com/reanahub/reana-server/commit/40b535698c9200d61eb62cf53c29d5f918cc5c25))
* **docker:** remove unused image release job ([#874](https://github.com/reanahub/reana-server/issues/874)) ([0e62717](https://github.com/reanahub/reana-server/commit/0e62717e46321fa63e9a7b8f74d4a75c5e1fe591))
* **jsonlint:** add JSON linting ([#732](https://github.com/reanahub/reana-server/issues/732)) ([cc3753a](https://github.com/reanahub/reana-server/commit/cc3753a522b732ff3c6f3d5ae90262551577cdd6))
* **markdownlint:** add Markdown linting ([#735](https://github.com/reanahub/reana-server/issues/735)) ([d05e5af](https://github.com/reanahub/reana-server/commit/d05e5affe0de3153d56183fb8d1ca83b17daad95))
* **markdownlint:** less permissive global configuration ([#763](https://github.com/reanahub/reana-server/issues/763)) ([f0b4d72](https://github.com/reanahub/reana-server/commit/f0b4d72bb946007816192f43c9e401bb40cf95e7))
* **prettier:** add Prettier code formatting checks ([#737](https://github.com/reanahub/reana-server/issues/737)) ([e04d1fd](https://github.com/reanahub/reana-server/commit/e04d1fdd679bc576e685ca0bab978594da775c35))
* **pytest:** move to PostgreSQL 18.6 ([#818](https://github.com/reanahub/reana-server/issues/818)) ([5a65428](https://github.com/reanahub/reana-server/commit/5a6542834641bc4d7a2fc6a00273a03827279cdf))
* **release-please:** upgrade action to v5 ([#806](https://github.com/reanahub/reana-server/issues/806)) ([478606f](https://github.com/reanahub/reana-server/commit/478606fd9580fac98acdcf2b1fc774ed2111a34b))
* **run-tests:** add usage help and refactor options ([#763](https://github.com/reanahub/reana-server/issues/763)) ([40818a2](https://github.com/reanahub/reana-server/commit/40818a2e34eb797172e7037ffa61129e56e55c06))
* **run-tests:** improve old DB container cleanup ([#771](https://github.com/reanahub/reana-server/issues/771)) ([8dcb6ac](https://github.com/reanahub/reana-server/commit/8dcb6acdb3542c36e3bc660be5ef06a9be56636a))
* **run-tests:** use clear headings and highlight errors ([#878](https://github.com/reanahub/reana-server/issues/878)) ([41100b8](https://github.com/reanahub/reana-server/commit/41100b81797ad0f73e169780691487690ef3b241))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#726](https://github.com/reanahub/reana-server/issues/726)) ([bd3d24a](https://github.com/reanahub/reana-server/commit/bd3d24a5a5768d6ba9ef4aa9b2d31d8c91ce4a9c))
* **runners:** upgrade CI runners to Ubuntu 22.04 ([#726](https://github.com/reanahub/reana-server/issues/726)) ([b5d4e54](https://github.com/reanahub/reana-server/commit/b5d4e541afaaa0e5240c51af324accd08873f2ee))
* **shfmt:** add shfmt code formatting checks ([#734](https://github.com/reanahub/reana-server/issues/734)) ([1dcc563](https://github.com/reanahub/reana-server/commit/1dcc56380adc5987d2ba9becd2de643166542038))
* **yamllint:** add YAML linting ([#733](https://github.com/reanahub/reana-server/issues/733)) ([c36c461](https://github.com/reanahub/reana-server/commit/c36c461352cb19ff3f8b9f2901d7520482065e12))


### Documentation

* **launch:** document validation warnings ([#808](https://github.com/reanahub/reana-server/issues/808)) ([dddbd0f](https://github.com/reanahub/reana-server/commit/dddbd0fa731d7e4b050ec40ad55f97b3929ac5fd)), refs [#803](https://github.com/reanahub/reana-server/issues/803)
* **openapi:** clarify the brief option of workflow diffs ([#894](https://github.com/reanahub/reana-server/issues/894)) ([39b6711](https://github.com/reanahub/reana-server/commit/39b67116541f21b56e59f98b467510e4635ff031))
* **openapi:** declare PDF previews in download API ([#814](https://github.com/reanahub/reana-server/issues/814)) ([07e264a](https://github.com/reanahub/reana-server/commit/07e264a6f3d7ab26dc838ec610fc38b620553e20))
* **openapi:** declare unknown workspace sizes as null ([#881](https://github.com/reanahub/reana-server/issues/881)) ([72a203b](https://github.com/reanahub/reana-server/commit/72a203b5ea15d444f880272681cc991317f64bc3))
* **openapi:** merge duplicate 503 responses ([#842](https://github.com/reanahub/reana-server/issues/842)) ([0b2e0f5](https://github.com/reanahub/reana-server/commit/0b2e0f541937a9db4a5ab6ffb23b59d414ab6b01)), refs [#836](https://github.com/reanahub/reana-server/issues/836)
* **openapi:** remove version clause from reana.yaml example ([#868](https://github.com/reanahub/reana-server/issues/868)) ([b886536](https://github.com/reanahub/reana-server/commit/b886536762fda321a2cf713613d2ad105533a9b8))

## [0.9.4](https://github.com/reanahub/reana-server/compare/0.9.3...0.9.4) (2024-11-29)

### Build

* **python:** bump shared REANA packages as of 2024-11-28 ([#714](https://github.com/reanahub/reana-server/issues/714)) ([94fbf77](https://github.com/reanahub/reana-server/commit/94fbf7766218f4ffaf3f23be64ec6d46be1acb00))

### Features

* **config:** make ACCOUNTS_USERINFO_HEADERS customisable ([#713](https://github.com/reanahub/reana-server/issues/713)) ([8c01d51](https://github.com/reanahub/reana-server/commit/8c01d513c2365f337c26a2211c2ddb82df4186d4))
* **config:** make APP_DEFAULT_SECURE_HEADERS customisable ([#713](https://github.com/reanahub/reana-server/issues/713)) ([1919358](https://github.com/reanahub/reana-server/commit/1919358cb3b05f09bceff9a904e9607760bc3fb1))
* **config:** make PROXYFIX_CONFIG customisable ([#713](https://github.com/reanahub/reana-server/issues/713)) ([5b6c276](https://github.com/reanahub/reana-server/commit/5b6c276f57f642cc0965f096fa59875b9599df08))
* **config:** support password-protected redis ([#713](https://github.com/reanahub/reana-server/issues/713)) ([a2aad8a](https://github.com/reanahub/reana-server/commit/a2aad8ac506b98e5c29d357cec65172b6437cc8f))
* **ext:** improve error message for db decryption error ([#713](https://github.com/reanahub/reana-server/issues/713)) ([bbab1bf](https://github.com/reanahub/reana-server/commit/bbab1bf7338e9790e2195a02e320df16db1826f6))

### Bug fixes

* **config:** do not set DEBUG programmatically ([#713](https://github.com/reanahub/reana-server/issues/713)) ([c98cbc1](https://github.com/reanahub/reana-server/commit/c98cbc1d15afca9309e4839db543ac19cd2036ce))
* **config:** read secret key from env ([#713](https://github.com/reanahub/reana-server/issues/713)) ([6ee6422](https://github.com/reanahub/reana-server/commit/6ee6422d87d38339b359ad7a306575b97f210440))
* **get_workflow_specification:** avoid returning null parameters ([#689](https://github.com/reanahub/reana-server/issues/689)) ([46633d6](https://github.com/reanahub/reana-server/commit/46633d6bcc151c73880f9ecbd2c02d2246492794))
* **reana-admin:** respect service domain when cleaning sessions ([#687](https://github.com/reanahub/reana-server/issues/687)) ([ede882d](https://github.com/reanahub/reana-server/commit/ede882d384ae0959eb8a9484b7d491baa628a1ee))
* **set_workflow_status:** publish workflows to submission queue ([#691](https://github.com/reanahub/reana-server/issues/691)) ([6e35bd7](https://github.com/reanahub/reana-server/commit/6e35bd776e17c1bc04145c68c1f5ea3ce5143b7e)), closes [#690](https://github.com/reanahub/reana-server/issues/690)
* **start:** validate endpoint parameters ([#689](https://github.com/reanahub/reana-server/issues/689)) ([d2d3673](https://github.com/reanahub/reana-server/commit/d2d3673dac8917d746ddafd84bb3660e7f83c9b6))

### Continuous integration

* **commitlint:** improve checking of merge commits ([#689](https://github.com/reanahub/reana-server/issues/689)) ([69f45fc](https://github.com/reanahub/reana-server/commit/69f45fc3aae9bc625ed733de9af13eb7c0111048))

## [0.9.3](https://github.com/reanahub/reana-server/compare/0.9.2...0.9.3) (2024-03-04)

### Build

* **deps:** pin invenio-userprofiles to 1.2.4 ([#665](https://github.com/reanahub/reana-server/issues/665)) ([d6cb168](https://github.com/reanahub/reana-server/commit/d6cb16854aea78d852ab43987a44933a9d6fbcad))
* **docker:** non-editable submodules in "latest" mode ([#656](https://github.com/reanahub/reana-server/issues/656)) ([d16fefb](https://github.com/reanahub/reana-server/commit/d16fefb421e1d0cc712006c6a697ea67057b1f6c))
* **python:** bump all required packages as of 2024-03-04 ([#674](https://github.com/reanahub/reana-server/issues/674)) ([f40b82f](https://github.com/reanahub/reana-server/commit/f40b82f983d295348a4a5a537b4147a9dc8b6dae))
* **python:** bump shared modules ([#676](https://github.com/reanahub/reana-server/issues/676)) ([47ad3ca](https://github.com/reanahub/reana-server/commit/47ad3caab04119568b0f790075784aae59c3818d))
* **python:** bump shared REANA packages as of 2024-03-04 ([#674](https://github.com/reanahub/reana-server/issues/674)) ([aa18394](https://github.com/reanahub/reana-server/commit/aa18394458d56806913e224e1b6651a177d18b39))

### Code refactoring

* **docs:** move from reST to Markdown ([#671](https://github.com/reanahub/reana-server/issues/671)) ([b6d1799](https://github.com/reanahub/reana-server/commit/b6d1799552085e1a9c2ad53eafcd572f1af4f3bf))

### Code style

* **black:** format with black v24 ([#670](https://github.com/reanahub/reana-server/issues/670)) ([6d2b898](https://github.com/reanahub/reana-server/commit/6d2b898b2322e6677739fdb1c3bd3916a3cf0887))

### Continuous integration

* **commitlint:** addition of commit message linter ([#665](https://github.com/reanahub/reana-server/issues/665)) ([2b43ecc](https://github.com/reanahub/reana-server/commit/2b43eccdd7587970f92093b4d315a7a90b5f45ac))
* **commitlint:** allow release commit style ([#675](https://github.com/reanahub/reana-server/issues/675)) ([e0299ef](https://github.com/reanahub/reana-server/commit/e0299efb273f2c95f88f86261c97a4bc6100786d))
* **commitlint:** check for the presence of concrete PR number ([#669](https://github.com/reanahub/reana-server/issues/669)) ([87c6145](https://github.com/reanahub/reana-server/commit/87c6145e636d852ba5fd5ca6fa2cfc23ff6563d2))
* **pytest:** move to PostgreSQL 14.10 ([#672](https://github.com/reanahub/reana-server/issues/672)) ([e888ddd](https://github.com/reanahub/reana-server/commit/e888ddd70d8ca17d4567c24b7d78a57bf6f8e060))
* **release-please:** initial configuration ([#665](https://github.com/reanahub/reana-server/issues/665)) ([1d5e7c5](https://github.com/reanahub/reana-server/commit/1d5e7c5f4c3d471d0b2028274ec1785b53552d89))
* **release-please:** update version in Dockerfile/OpenAPI specs ([#668](https://github.com/reanahub/reana-server/issues/668)) ([3b3dc41](https://github.com/reanahub/reana-server/commit/3b3dc418f40d5ce461e4a7418178f6a8cec2721f))
* **shellcheck:** fix exit code propagation ([#669](https://github.com/reanahub/reana-server/issues/669)) ([d7eac6b](https://github.com/reanahub/reana-server/commit/d7eac6b26742797cb1b2c7077071fc3d2053aff1))

### Documentation

* **authors:** complete list of contributors ([#673](https://github.com/reanahub/reana-server/issues/673)) ([71b3f38](https://github.com/reanahub/reana-server/commit/71b3f387b0816e23a3315c379ed45af0bb6661a3))

## 0.9.2 (2023-12-12)

* Adds automated multi-platform container image building for amd64 and arm64 architectures.
* Adds metadata labels to Dockerfile.
* Changes workflow scheduler logging behaviour to also report the main reason behind scheduling errors to the users.
* Fixes runtime uWSGI warning by rebuilding uWSGI with the PCRE support.

## 0.9.1 (2023-09-27)

* Adds new `prune_workspace` endpoint to allow users to delete all the files of a workflow, specifying whether to also delete the inputs and/or the outputs.
* Adds new `interactive-session-cleanup` command that can be used by REANA administrators to close interactive sessions that are inactive for more than the specified number of days.
* Adds logic to support SSO with third-party Keycloak authentication services.
* Adds the timestamp of when the workflow was stopped (`run_stopped_at`) to the workflow list and the workflow status endpoints.
* Adds the content of the `REANA_GITLAB_HOST` environment variable to the list of GitLab instances from which it is possible to launch a workflow.
* Adds progress meter to the logs of the periodic quota updater.
* Changes CPU and disk quota calculations to improve the performance of periodic quota updater.
* Changes the system status report to simplify and clarify the disk usage summary.
* Changes `check-workflows` command to also check the presence of workspaces on the shared volume.
* Changes `check-workflows` command to not show in-sync runs by default. If needed, they can be shown using the new `--show-all` option.
* Changes `launch` endpoint to also include the warnings of the validation of the workflow specification.
* Changes OpenAPI specification of the `info` endpoint to return the maximum inactivity time before automatic closure of interactive sessions.
* Changes `apispec` dependency version in order to be compatible with `PyYAML` v6.
* Changes `reana-admin` command options to require the passing of `--admin-access-token` argument more globally.
* Fixes the workflow priority calculation to avoid workflows stuck in the `queued` status when the number of allowed concurrent workflow is set to zero.
* Fixes GitLab integration to automatically redirect the user to the correct URL when the access request is accepted.
* Fixes `quota-set-default-limits` command to propagate default quota limits to all users without custom quota limit values.
* Fixes authentication flow to correctly deny access to past revoked tokens in case the same user has also other new active tokens.
* Fixes email templates to show the correct `kubectl` commands when REANA is deployed inside a non-default namespace or with a custom component name prefix.
* Fixes email sender for system emails to `notifications.email_config.sender` Helm value.
* Fixes email receiver for token request emails to use `notifications.email_config.receiver` Helm value.
* Fixes `start-scheduler` command to gracefully stop when being terminated.
* Fixes container image names to be Podman-compatible.

## 0.9.0 (2023-01-19)

* Adds new `/api/launch` endpoint that allows running workflows from remote sources.
* Adds new `get_workflow_retention_rules` endpoint that allows to retrieve the workspace file retention rules of a workflow.
* Adds `queue-consume` command that can be used by REANA administrators to remove specific messages from the queue.
* Adds configuration environment variable to set an API rate limit for slow endpoints (`REANA_RATELIMIT_SLOW`).
* Adds REANA specification validation utilities.
* Adds `retention-rules-apply` command that can be used by REANA administrators to apply pending retention rules.
* Adds `retention-rules-extend` command that can be used by REANA administrators to extend the duration of active retentions rules.
* Adds `check-workflows` command that can be used by REANA administrators to check for out-of-sync workflows and interactive sessions.
* Changes OpenAPI specification to include missing response schema elements and some other small enhancements.
* Changes `/api/info` endpoint to also include the kubernetes maximum memory limit, the kubernetes default memory limit and the maximum workspace retention period.
* Changes `start_workflow` endpoint to validate the REANA specification of the workflow.
* Changes `create_workflow` endpoint to populate workspace retention rules for the workflow.
* Changes `start_workflow` endpoint to disallow restarting a workflow when retention rules are pending.
* Changes API rate limiter error messages to be more verbose.
* Changes workflow scheduler to allow defining the checks needed to assess whether the cluster can start new workflows.
* Changes the Invenio dependencies to the latest versions.
* Changes OAuth configuration to enable the new CERN SSO.
* Changes to PostgreSQL 12.13.
* Changes GitLab integration to also retrieve user's projects that are in groups and subgroups.
* Changes the base image of the component to Ubuntu 20.04 LTS and reduces final Docker image size by removing build-time dependencies.
* Fixes issue when irregular number formats are passed to `REANA_SCHEDULER_REQUEUE_COUNT` configuration environment variable.
* Fixes GitLab integration error reporting in case user exceeds CPU or Disk quota usage limits.
* Fixes CERN OIDC authentication to possibly allow eduGAIN and social login users.

## 0.8.4 (2022-02-23)

* Changes workflow scheduler to count number of workflow retries.

## 0.8.3 (2022-02-10)

* Adds Kubernetes job memory limits validation before publishing workflow submission.

## 0.8.2 (2022-02-07)

* Adds email validation to the `user-create` command used by the REANA administrators.
* Adds workflow name validation to the `create_workflow` endpoint.
* Changes `/api/info` endpoint to return a list of supported compute backends.
* Changes `/api/status` endpoint to calculate the cluster health status based on the availablity instead of the usage.

## 0.8.1 (2021-11-29)

* Changes `quota-set` command used by the REANA administrators to use the resource type along with a resource name for specifying the resource.
* Changes email validation used in `create-admin-user` command by the REANA administrators to be more permissive.

## 0.8.0 (2021-11-22)

* Adds users quota accounting.
* Adds support for Snakemake workflow engine.
* Adds `include_progress` and `include_workspace_size` query args to workflow list endpoint.
* Adds workflow prioritization in the queue by complexity.
* Adds `priority` and `min_job_memory` params to workflow submission publisher.
* Adds Yadage workflow specification loading to `start_workflow` endpoint.
* Adds a check in scheduler if at least one workflow job could be started in Kubernetes.
* Adds configuration environment variable to set workflow scheduling policy (`REANA_WORKFLOW_SCHEDULING_POLICY`).
* Adds configuration environment variable to set a timeout between consuming workflows (`REANA_SCHEDULER_REQUEUE_SLEEP`).
* Adds configuration environment variable to set an API rate limiter (`REANA_RATELIMIT_AUTHENTICATED_USER`, `REANA_RATELIMIT_GUEST_USER`).
* Adds new `info` endpoint allowing to retrieve information about cluster capabilities such as available workspaces.
* Changes workflow execution consumer to receive only one message at a time.
* Changes to PostgreSQL 12.8.

## 0.7.6 (2021-07-05)

* Changes internal dependencies.

## 0.7.5 (2021-04-28)

* Adds support for listing files using glob patterns.
* Adds support for glob patterns and directory downloads, packaging the content into a zip file.

## 0.7.4 (2021-03-17)

* Adds configuration to set a timeout between `reana_ready` checks. (`REANA_SCHEDULER_SECONDS_TO_WAIT_FOR_REANA_READY`)
* Fixes start workflow endpoint to work with unspecified `operational_options` parameter
* Fixes workflow scheduling bug in which failed worfklows would count as running, reaching `REANA_MAX_CONCURRENT_BATCH_WORKFLOWS` and therefore, blocking the `job-submission` queue.

## 0.7.3 (2021-02-03)

* Adds optional email confirmation step after users sign up.
* Changes email notifications with enriched instructions on how to grant user tokens.

## 0.7.2 (2020-11-24)

* Changes rate limiting defaults to allow up to 20 connections per second.
* Fixes minor code warnings.

## 0.7.1 (2020-11-10)

* Fixes REANA \<-> GitLab synchronisation for projects having additional external webhooks.
* Fixes restarting of Yadage and CWL workflows.
* Fixes conflicting `kombu` installation requirements by requiring Celery version 4.
* Changes `/api/you` endpoint to include REANA server version information.

## 0.7.0 (2020-10-20)

* Adds new endpoint to request user tokens.
* Adds email notifications on relevant events such as user token granted/revoked.
* Adds new templating system for notification email bodies.
* Adds possibility to query logs for a single workflow step.
* Adds endpoint to retrieve the workflow specification used for the workflow run.
* Adds preview flag to download file endpoint.
* Adds validation of submitted operational options before starting a workflow.
* Adds possibility to upload empty files.
* Adds new block size option to specify the type of units to use for disk size.
* Adds a possibility to upload new workflow definitions before restarting a workflow.
* Adds new command to generate status report for the REANA administrators; useful as a cronjob.
* Adds user token management commands to grant and revoke user tokens.
* Adds support for local user management.
* Adds pinning of all Python dependencies allowing to easily rebuild component images at later times.
* Fixes bug related to rescheduling deleted workflows.
* Changes `REANA_URL` configuration variable to more precise `REANA_HOSTNAME`.
* Changes workflow list endpoint response payload to include workflow progress information.
* Changes import/export commands with respect to new user model fields.
* Changes submodule installation in editable mode for live code updates for developers.
* Changes pre-requisites to Invenio-Accounts 1.3.0 to support REST API.
* Changes `/api/me` to `/api/you` endpoint due to conflict with Invenio-Accounts.
* Changes base image to use Python 3.8.
* Changes code formatting to respect `black` coding style.
* Changes documentation to single-page layout.

## 0.6.1 (2020-05-25)

* Upgrades REANA-Commons package using latest Kubernetes Python client version.
* Pins Flask and Invenio dependencies to fix REANA 0.6 installation troubles.

## 0.6.0 (2019-12-20)

* Fixes bug with big file uploads by using data streaming.
* Adds user login endpoints using OAuth, currently configured to work with CERN
  SSO but extensible to use other OAuth providers such as GitHub, more in [Invenio-OAuthClient](https://invenio-oauthclient.readthedocs.io/en/latest/).
* Adds endpoints to integrate with GitLab (for retrieving user projects and creating/deleting webhooks).
* Adds new endpoint `/me` to retrieve user information.
* Improves security by allowing requests only with `REANA_URL` in the host header, avoiding host header injection attacks.
* Initialisation logs moved from `stdout` to `/var/log/reana-server-init-output.log`.

## 0.5.0 (2019-04-23)

* Adds new endpoint to compare two workflows. The output is a `git` like
  diff which can be configured to show differences at metadata level,
  workspace level or both.
* Adds new endpoint to retrieve workflow parameters.
* Adds new endpoint to query the disk usage of a given workspace.
* Adds new endpoints to delete and move files whithin the workspace.
* Adds new endpoints to open and close interactive sessions inside the
  workspace.
* Workflow start does not send start requests to REANA Workflow Controller
  straight away, instead it will decide whether REANA can execute it or queue
  it depending on a set of conditions, currently it depends on the number of
  running jobs in the cluster.
* Adds new administrator command to export and import all REANA users.

## 0.4.0 (2018-11-06)

* Improves REST API documentation rendering.
* Enhances test suite and increases code coverage.
* Changes license to MIT.

## 0.3.1 (2018-09-07)

* Harmonises date and time outputs amongst various REST API endpoints.
* Pins REANA-Commons, REANA-DB and Bravado dependencies.

## 0.3.0 (2018-08-10)

* Adds support of Serial workflows.
* Adds API protection with API tokens.

## 0.2.0 (2018-04-19)

* Adds support of Common Workflow Language workflows.
* Adds support of specifying workflow names in REST API requests.
* Improves error messages and information.

## 0.1.0 (2018-01-30)

* Initial public release.
