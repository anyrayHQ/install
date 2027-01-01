# AWS Marketplace EKS templates

`build_templates.py` writes two templates. The output is a build product and is not checked in.

| Template | What it creates | What the buyer does next |
| --- | --- | --- |
| `anyray-eks-existing-cluster.yaml` | Database, secrets, pod role; writes the two Kubernetes Secrets into namespace `anyray` | Runs the `InstallCommand` output |
| `anyray-eks-new-cluster.yaml` | The same, plus network, EKS Auto Mode cluster, HTTPS load balancer and the chart install | Points DNS at the load balancer |

```sh
python3 -m pip install -r aws/marketplace-eks/requirements.txt
python3 aws/marketplace-eks/build_templates.py \
  --registry 709825985650.dkr.ecr.us-east-1.amazonaws.com/<seller> --chart-version X.Y.Z --out-dir aws/marketplace-eks/build
```

- The chart is the Marketplace variant (`helm/marketplace/build-chart.mjs`), pushed to the `anyray` repository of the seller registry.
- `--test-chart oci://<account>.dkr.ecr.<region>.amazonaws.com/<repository>/anyray` replaces `--registry` for a test build from your own ECR. The templates are marked a test build.
- The build reads the quick-launch template for shared parameters, Bedrock permissions and load balancer settings.

## How the chart is installed

`setup_function.py` only calls AWS. `deploy_function.py` works in the cluster and runs Helm, which it downloads at
launch from `get.helm.sh` and checks against a pinned SHA-256. The listing must say that a launch needs that download.

In the buyer's own cluster the function makes itself cluster admin through an EKS access entry, writes the Secrets
and removes the entry again. The cluster must use access entries (`API` or `API_AND_CONFIG_MAP`).

## Replacing the deployment token

Updating the stack with another `DeploymentTokenSecretId` copies the token and restarts the pods. A token changed
inside the same secret is not picked up: give the parameter in its other form (ARN instead of name, or the reverse).
In your own cluster, run the new `InstallCommand` afterwards.

## Deleting a stack

- The database is kept as a final snapshot. The secrets under `<stack>/anyray/`, including the content key, are
  deleted: content in the snapshot can only be read with a copy of that key.
- Own cluster: the release, namespace and Secrets stay. Remove them with `helm uninstall anyray -n anyray` and
  `kubectl delete namespace anyray`.
- New cluster: the release is uninstalled and the cluster deleted.

## Inventory and permissions

```sh
python3 aws/marketplace-eks/inventory.py <built template>                        # services, types, actions
python3 aws/marketplace-eks/inventory.py <built template> --quick-launch-policy  # for the 4000-character field
```

The buyer list comes from the CloudFormation handler permissions in `handler_permissions.json`
(public resource schemas) plus what the launch needs. No real launch with only these actions has verified it.
The short policy uses verb wildcards, so it grants more than the full list.
