"""Try to create the Always Free A1 render worker (1 OCPU / 6 GB / 50 GB boot; resize up to 4 / 24 free later). Idempotent.
Exit codes: 0 = exists or created, 3 = out of capacity (retry later), 1 = other error / refused.

FREE-ONLY GUARANTEE: it launches nothing unless every check below passes, and any check that cannot
be run counts as a failure (it refuses instead of guessing):
  1. shape is VM.Standard.A1.Flex (Always Free ARM), balanced disk performance (10 VPU/GB, the free level)
  2. all A1 servers in every compartment + this one <= 4 OCPU / 24 GB (Oracle's Always Free ARM allowance)
  3. all boot + block volumes in every compartment + this boot disk <= 200 GB (Always Free storage)
  4. Oracle's own limits service still shows enough A1 room
Checks 2-3 do not trust account limits, so they hold even if the account were ever upgraded to Pay-As-You-Go.
Run with --check to run every check without launching anything.

TELEGRAM: pings the allow-listed chat once when the server is created, and once more with its IP when it is
running. Each ping is sent once (a marker in $STATE_DIRECTORY is written only after Telegram accepts it, so a
failed ping is retried on the next run). --test-ping sends a test message and exits."""
import configparser, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
import oci

NAME = 'ytf-worker-a1'; SHAPE = 'VM.Standard.A1.Flex'; OCPUS = 1; MEM = 6; BOOT_GB = 50; BOOT_VPUS = 10
FREE_A1_OCPUS = 4; FREE_A1_MEM_GB = 24; FREE_STORAGE_GB = 200
GONE = ('TERMINATED', 'TERMINATING')
CHECK_ONLY = '--check' in sys.argv

def cred(n):
    cd = os.environ.get('CREDENTIALS_DIRECTORY')       # set by systemd LoadCredentialEncrypted=
    if cd:
        return open(os.path.join(cd, n)).read()
    return subprocess.run(['systemd-creds', 'decrypt', f'--name={n}', f'/etc/credstore.encrypted/{n}', '-'],
                          capture_output=True, check=True).stdout.decode()

def log(**kw):
    print(json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **kw}), flush=True)

def telegram(text):
    try:
        chat = re.search(r'allowed_chat_id\s*=\s*(-?\d+)', open('/etc/ytf/config.toml').read()).group(1)
        tok = cred('ytf.telegram-token').strip()
        body = urllib.parse.urlencode({'chat_id': chat, 'text': text, 'disable_web_page_preview': 'true'}).encode()
        with urllib.request.urlopen(f'https://api.telegram.org/bot{tok}/sendMessage', body, timeout=20) as r:
            return json.load(r).get('ok') is True
    except Exception as e:
        log(result='telegram_error', err=type(e).__name__); return False

def notify_once(key, text):
    marker = os.path.join(os.environ.get('STATE_DIRECTORY', '/var/lib/ytf-a1'), f'notified-{key}')
    if os.path.exists(marker):
        return
    if telegram(text):
        open(marker, 'w').write(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        log(result='telegram_sent', key=key)

def public_ip(inst_id):
    for a in comp.list_vnic_attachments(T, instance_id=inst_id).data:
        if a.lifecycle_state == 'ATTACHED':
            ip = net.get_vnic(a.vnic_id).data.public_ip
            if ip:
                return ip
    return None

CREATED_MSG = ('🎉 Got the free Oracle A1 server!\n\nytf-worker-a1: 1 OCPU / 6 GB RAM / 50 GB disk (resize to 2 / 12 later, still free), Mumbai, ₹0 (Always Free).\n'
               "It's starting up now. I'll send the IP when it's running.")

def refuse(reason):
    log(result='refused', reason=reason); sys.exit(1)

def all_pages(fn, *a, **kw):
    return oci.pagination.list_call_get_all_results(fn, *a, **kw).data

cp = configparser.ConfigParser(); cp.read_string(cred('ytf.oci-config')); d = cp['DEFAULT']
cfg = {'user': d['user'], 'fingerprint': d['fingerprint'], 'tenancy': d['tenancy'], 'region': d['region'], 'key_content': cred('ytf.oci-api-key')}
T = cfg['tenancy']
idn, comp, net, lim, blk = (oci.identity.IdentityClient(cfg), oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg),
                            oci.limits.LimitsClient(cfg), oci.core.BlockstorageClient(cfg))

# Guard 1: only the free shape, free disk performance, and a request that fits the allowance on its own.
if SHAPE != 'VM.Standard.A1.Flex' or OCPUS > FREE_A1_OCPUS or MEM > FREE_A1_MEM_GB or BOOT_GB > FREE_STORAGE_GB or BOOT_VPUS != 10:
    refuse('settings at the top of the script are outside Always Free')

try:
    comps = [T] + [c.id for c in all_pages(idn.list_compartments, T, compartment_id_in_subtree=True, access_level='ANY')
                   if c.lifecycle_state == 'ACTIVE']
    instances = [i for c in comps for i in all_pages(comp.list_instances, c) if i.lifecycle_state not in GONE]
    boots = [v for c in comps for v in all_pages(blk.list_boot_volumes, compartment_id=c) if v.lifecycle_state not in GONE]
    vols = [v for c in comps for v in all_pages(blk.list_volumes, compartment_id=c) if v.lifecycle_state not in GONE]
except Exception as e:
    refuse(f'could not list servers/disks, so cannot prove this stays free: {str(e)[:200]}')

if '--test-ping' in sys.argv:
    sys.exit(0 if telegram('🔔 Test: the A1 server hunter can reach you on Telegram. Still searching, nothing created yet.') else 1)

for i in instances:
    if i.display_name == NAME:
        log(result='exists', state=i.lifecycle_state, id=i.id)
        notify_once('created', CREATED_MSG)
        if i.lifecycle_state == 'RUNNING':
            ip = public_ip(i.id)
            if ip:
                notify_once('ready', f'✅ ytf-worker-a1 is running.\n\nIP: {ip}\nSSH: ssh -i <a1 key> ubuntu@{ip}\n\n'
                                     'Next step: set it up as the render worker.')
        sys.exit(0)

# Guard 2: A1 total across all compartments.
a1 = [i for i in instances if i.shape == SHAPE]
used_ocpu = sum((i.shape_config.ocpus or 0) for i in a1 if i.shape_config)
used_mem = sum((i.shape_config.memory_in_gbs or 0) for i in a1 if i.shape_config)
if any(not i.shape_config for i in a1):
    refuse('an A1 server has no size info, cannot add up usage')
if used_ocpu + OCPUS > FREE_A1_OCPUS or used_mem + MEM > FREE_A1_MEM_GB:
    refuse(f'A1 would be {used_ocpu + OCPUS} OCPU / {used_mem + MEM} GB, over free {FREE_A1_OCPUS} / {FREE_A1_MEM_GB}')

# Guard 3: total disk across all compartments.
used_gb = sum(v.size_in_gbs or 0 for v in boots) + sum(v.size_in_gbs or 0 for v in vols)
if used_gb + BOOT_GB > FREE_STORAGE_GB:
    refuse(f'disks would be {used_gb + BOOT_GB} GB, over free {FREE_STORAGE_GB} GB')

# Guard 4: Oracle's own limits view.
ad = idn.list_availability_domains(T).data[0].name
try:
    for res, need in (('standard-a1-core-count', OCPUS), ('standard-a1-memory-count', MEM)):
        av = lim.get_resource_availability('compute', res, T, availability_domain=ad).data.available
        if av is None or av < need:
            refuse(f'{res} available={av} < {need}')
except oci.exceptions.ServiceError as e:
    refuse(f'limits check failed: {e.status} {e.code}')

if CHECK_ONLY:
    log(result='check_ok', a1_used=f'{used_ocpu}/{FREE_A1_OCPUS} OCPU, {used_mem}/{FREE_A1_MEM_GB} GB',
        disk_used=f'{used_gb}/{FREE_STORAGE_GB} GB', after_launch=f'{used_ocpu + OCPUS} OCPU, {used_mem + MEM} GB, {used_gb + BOOT_GB} GB disk',
        compartments=len(comps), servers=[f'{i.display_name} ({i.shape})' for i in instances])
    sys.exit(0)

subnet = next(s for s in net.list_subnets(T).data if s.display_name == 'subnet-omonlyme')
img = next(i for i in comp.list_images(T, operating_system='Canonical Ubuntu', operating_system_version='24.04',
                                        shape=SHAPE, sort_by='TIMECREATED').data if 'Minimal' not in i.display_name)
pub = open('/srv/ytf/data/a1_ssh.pub').read().strip()
details = oci.core.models.LaunchInstanceDetails(
    availability_domain=ad, compartment_id=T, display_name=NAME, shape=SHAPE,
    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEM),
    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img.id, boot_volume_size_in_gbs=BOOT_GB,
                                                                 boot_volume_vpus_per_gb=BOOT_VPUS),
    create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True, display_name=NAME),
    metadata={'ssh_authorized_keys': pub}, freeform_tags={'ytf': 'render-worker'})
try:
    r = comp.launch_instance(details).data
    log(result='created', id=r.id, image=img.display_name)
    notify_once('created', CREATED_MSG); sys.exit(0)
except oci.exceptions.ServiceError as e:
    cap = 'capacity' in (e.message or '').lower()
    log(result='out_of_capacity' if cap else 'error', status=e.status, code=e.code, msg=(e.message or '')[:200])
    sys.exit(3 if cap else 1)
