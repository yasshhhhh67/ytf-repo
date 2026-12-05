"""Create the second Always Free E2.1.Micro server (for the clipping channel). Idempotent.
Exit codes: 0 = exists or created, 3 = out of capacity (retry later), 1 = other error / refused.

FREE-ONLY GUARANTEE: it launches nothing unless every check below passes, and any check that cannot be run
counts as a failure (it refuses instead of guessing):
  1. shape is VM.Standard.E2.1.Micro (fixed 1/8 OCPU, 1 GB), balanced disk (10 VPU/GB, the free level)
  2. E2.1.Micro servers in every compartment + this one <= 2 (Oracle's Always Free allowance)
  3. all boot + block volumes in every compartment + this disk + room reserved for the A1 worker <= 200 GB
  4. Oracle's own limits service still shows a free micro slot
Checks 2-3 do not trust account limits, so they hold even if the account were ever upgraded to Pay-As-You-Go.
Usage: micro_launch.py <ssh public key file> [--check]"""
import configparser, json, os, subprocess, sys, time
import oci

NAME = 'clip-micro'; SHAPE = 'VM.Standard.E2.1.Micro'; BOOT_GB = 50; BOOT_VPUS = 10
FREE_MICROS = 2; FREE_STORAGE_GB = 200
A1_NAME = 'ytf-worker-a1'; A1_RESERVE_GB = 50          # keep room so the A1 hunter can still succeed
GONE = ('TERMINATED', 'TERMINATING')
CHECK_ONLY = '--check' in sys.argv
args = [a for a in sys.argv[1:] if not a.startswith('--')]

def cred(n):
    cd = os.environ.get('CREDENTIALS_DIRECTORY')
    if cd:
        return open(os.path.join(cd, n)).read()
    return subprocess.run(['systemd-creds', 'decrypt', f'--name={n}', f'/etc/credstore.encrypted/{n}', '-'],
                          capture_output=True, check=True).stdout.decode()

def log(**kw):
    print(json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **kw}), flush=True)

def refuse(reason):
    log(result='refused', reason=reason); sys.exit(1)

def all_pages(fn, *a, **kw):
    return oci.pagination.list_call_get_all_results(fn, *a, **kw).data

cp = configparser.ConfigParser(); cp.read_string(cred('ytf.oci-config')); d = cp['DEFAULT']
cfg = {'user': d['user'], 'fingerprint': d['fingerprint'], 'tenancy': d['tenancy'], 'region': d['region'],
       'key_content': cred('ytf.oci-api-key')}
T = cfg['tenancy']
idn, comp, net, lim, blk = (oci.identity.IdentityClient(cfg), oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg),
                            oci.limits.LimitsClient(cfg), oci.core.BlockstorageClient(cfg))

# Guard 1
if SHAPE != 'VM.Standard.E2.1.Micro' or BOOT_GB > FREE_STORAGE_GB or BOOT_VPUS != 10:
    refuse('settings at the top of the script are outside Always Free')

try:
    comps = [T] + [c.id for c in all_pages(idn.list_compartments, T, compartment_id_in_subtree=True, access_level='ANY')
                   if c.lifecycle_state == 'ACTIVE']
    instances = [i for c in comps for i in all_pages(comp.list_instances, c) if i.lifecycle_state not in GONE]
    boots = [v for c in comps for v in all_pages(blk.list_boot_volumes, compartment_id=c) if v.lifecycle_state not in GONE]
    vols = [v for c in comps for v in all_pages(blk.list_volumes, compartment_id=c) if v.lifecycle_state not in GONE]
except Exception as e:
    refuse(f'could not list servers/disks, so cannot prove this stays free: {str(e)[:200]}')

def public_ip(inst_id):
    for a in comp.list_vnic_attachments(T, instance_id=inst_id).data:
        if a.lifecycle_state == 'ATTACHED':
            ip = net.get_vnic(a.vnic_id).data.public_ip
            if ip:
                return ip
    return None

for i in instances:
    if i.display_name == NAME:
        log(result='exists', state=i.lifecycle_state, id=i.id,
            ip=public_ip(i.id) if i.lifecycle_state == 'RUNNING' else None)
        sys.exit(0)

# Guard 2
micros = [i for i in instances if i.shape == SHAPE]
if len(micros) + 1 > FREE_MICROS:
    refuse(f'would be {len(micros) + 1} E2.1.Micro servers, over free {FREE_MICROS}')

# Guard 3
used_gb = sum(v.size_in_gbs or 0 for v in boots) + sum(v.size_in_gbs or 0 for v in vols)
reserve = 0 if any(i.display_name == A1_NAME for i in instances) else A1_RESERVE_GB
if used_gb + BOOT_GB + reserve > FREE_STORAGE_GB:
    refuse(f'disks would be {used_gb + BOOT_GB} GB (+{reserve} GB kept for A1), over free {FREE_STORAGE_GB} GB')

# Guard 4
ads = idn.list_availability_domains(T).data
ad = None
try:
    for a in ads:
        av = lim.get_resource_availability('compute', 'vm-standard-e2-1-micro-count', T, availability_domain=a.name).data.available
        if av is not None and av >= 1:
            ad = a.name; break
except oci.exceptions.ServiceError as e:
    refuse(f'limits check failed: {e.status} {e.code}')
if not ad:
    refuse('Oracle limits show no free E2.1.Micro slot in any availability domain')

if CHECK_ONLY:
    log(result='check_ok', micros_after=f'{len(micros) + 1}/{FREE_MICROS}',
        disk_after=f'{used_gb + BOOT_GB}/{FREE_STORAGE_GB} GB (+{reserve} reserved for A1)', ad=ad,
        servers=[f'{i.display_name} ({i.shape})' for i in instances])
    sys.exit(0)

if not args:
    refuse('pass the SSH public key file')
pub = open(args[0]).read().strip()
subnet = next(s for s in net.list_subnets(T).data if s.display_name == 'subnet-omonlyme')
img = next(i for i in comp.list_images(T, operating_system='Canonical Ubuntu', operating_system_version='24.04',
                                        shape=SHAPE, sort_by='TIMECREATED').data if 'Minimal' not in i.display_name)
details = oci.core.models.LaunchInstanceDetails(
    availability_domain=ad, compartment_id=T, display_name=NAME, shape=SHAPE,
    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img.id, boot_volume_size_in_gbs=BOOT_GB,
                                                                 boot_volume_vpus_per_gb=BOOT_VPUS),
    create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True, display_name=NAME),
    metadata={'ssh_authorized_keys': pub}, freeform_tags={'ytf': 'clip-channel'})
try:
    r = comp.launch_instance(details).data
    log(result='created', id=r.id, image=img.display_name, ad=ad)
except oci.exceptions.ServiceError as e:
    cap = 'capacity' in (e.message or '').lower()
    log(result='out_of_capacity' if cap else 'error', status=e.status, code=e.code, msg=(e.message or '')[:200])
    sys.exit(3 if cap else 1)
