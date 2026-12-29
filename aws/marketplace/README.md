# AWS Marketplace template

`build_template.py` derives the Marketplace variant from `../anyray-quicklaunch.template.yaml`.
The output is a build product and is not checked in.

```sh
python3 -m pip install -r aws/marketplace/requirements.txt
python3 aws/marketplace/build_template.py \
  --registry 709825985650.dkr.ecr.us-east-1.amazonaws.com/<seller> \
  --tag vX.Y.Z --out aws/marketplace/build/anyray-marketplace.yaml
```

- Repository names default to `gateway`, `optimizer` and `proxy`; override with `--gateway-repository` and so on.
- `--test-public-registry` replaces `--registry` with our public images. The result is marked a test build.
- The build fails when the standard template no longer has what a transform expects. Update the script with the change.

## Inventory and permissions

```sh
python3 aws/marketplace/inventory.py <built template>                        # services, types, actions
python3 aws/marketplace/inventory.py <built template> --quick-launch-policy  # for the 4000-character field
```

The buyer list comes from the CloudFormation handler permissions in `handler_permissions.json`
(public resource schemas) plus what the launch needs. No real launch with only these actions has verified it.
The short policy uses verb wildcards, so it grants more than the full list.

## Deployment secret

The seller's Quick Launch deployment parameter must be named `DeploymentTokenSecretId`,
and its secret string must be the deployment token alone.
The stack copies the token into its own secret at launch, so deleting the Marketplace secret later stops nothing.
CloudFormation does not copy a changed token again; after a rotation, update the stack's own secret.
