import copy,json,subprocess,yaml
from pathlib import Path
import os, sys
os.chdir(Path(__file__).resolve().parents[3])
def render_policies(*flags):
    rendered = subprocess.check_output(['helm', 'template', 'queue', 'charts/homelab-queue', *flags])
    return {d['metadata']['name']: d['spec'] for d in yaml.safe_load_all(rendered)
            if d and d['kind'] == 'ValidatingAdmissionPolicy'}


policies = render_policies()
def container(cpu='1',memory='1Gi',**kw):
 return dict(name='main',resources=dict(requests={'cpu':cpu,'memory':memory,'ephemeral-storage':'16Mi'}),**kw)
base=dict(metadata=dict(labels={'kueue.x-k8s.io/queue-name':'argo','kueue.x-k8s.io/priority-class':'homelab-compute'}),spec=dict(serviceAccountName='homelab-job',priorityClassName='homelab-nonpreempting',containers=[container()],schedulingGates=[dict(name='kueue.x-k8s.io/admission')]))
request=dict(namespace='homelab-jobs',operation='CREATE',userInfo=dict(username='operator'))
cases=[]
def case(name,obj,allowed,req=None,old=None): cases.append(dict(name=name,object=copy.deepcopy(obj),allowed=allowed,request=req or request,oldObject=old))
case('ordinary queued Pod',base,True)
for resource,value in [('cpu','31.251'),('memory','85Gi'),('ephemeral-storage','241Gi')]:
 obj=copy.deepcopy(base);obj['spec']['containers'][0]['resources']['requests'][resource]=value;case('large '+resource+' waits for dynamic quota',obj,True)
obj=copy.deepcopy(base);obj['spec']['containers'][0]['resources']['requests']['ephemeral-storage']='240Gi';case('exact scratch pool fits',obj,True)
obj=copy.deepcopy(base);obj['spec']['containers']=[container('15.625'),container('15.626')];case('aggregate waits for dynamic quota',obj,True)
obj=copy.deepcopy(base);obj['spec']['initContainers']=[container('34')];case('init peak waits for dynamic quota',obj,True)
obj=copy.deepcopy(base);obj['spec']['containers']=[container('30.25')];obj['spec']['initContainers']=[container('2',restartPolicy='Always')];case('sidecar aggregate waits for dynamic quota',obj,True)
obj=copy.deepcopy(base);obj['spec']['containers']=[container('30.25')];obj['spec']['initContainers']=[container('1',restartPolicy='Always'),container('30.25')];case('exact sidecar/init peak fits',obj,True)
obj=copy.deepcopy(base);obj['spec']['initContainers']=[container('31.25'),container('1',restartPolicy='Always')];case('later sidecar not charged to earlier init',obj,True)
obj=copy.deepcopy(base);obj['spec']['schedulingGates']=[];case('missing gate',obj,False)
obj=copy.deepcopy(base);obj['metadata']['labels']={};case('missing queue',obj,False)
obj=copy.deepcopy(base);obj['spec']['nodeName']='talos-worker-01';case('direct binding',obj,False)
obj=copy.deepcopy(base);obj['spec']['serviceAccountName']='ai-operator-job';obj['metadata']['labels']={};obj['spec']['schedulingGates']=[];case('operator bypasses queue',obj,True)
hook=copy.deepcopy(base)
hook['metadata']['labels']={}
hook['metadata']['ownerReferences']=[dict(apiVersion='batch/v1',kind='Job',name='argo-workflows-crd-install')]
hook['spec']['serviceAccountName']='argo-workflows-crd-install'
hook['spec']['schedulingGates']=[]
case('named Argo CRD hook is operational',hook,True)
obj=copy.deepcopy(hook);obj['metadata']['ownerReferences'][0]['name']='ordinary-job';case('hook account alone cannot bypass',obj,False)
obj=copy.deepcopy(hook);obj['spec']['serviceAccountName']='homelab-job';case('hook name alone cannot bypass',obj,False)
req=copy.deepcopy(request);req['namespace']='homelab-models';case('hook cannot bypass in another namespace',hook,False,req)
obj=copy.deepcopy(hook);obj['metadata']['labels']=copy.deepcopy(base['metadata']['labels']);case('operational hook must stay outside queue',obj,False)
obj=copy.deepcopy(base);obj['spec']['schedulingGates']=[];req=copy.deepcopy(request);req['operation']='UPDATE';case('unprivileged gate removal',obj,False,req,base)
req=copy.deepcopy(req);req['userInfo']['username']='system:serviceaccount:kueue-system:kueue-controller-manager';case('Kueue gate removal',obj,True,req,base)
gateway=dict(metadata=dict(labels={'app':'wake-ollama'},ownerReferences=[dict(apiVersion='apps/v1',kind='ReplicaSet',name='wake-ollama-abc',controller=True)]),spec=dict(serviceAccountName='wake-ollama',nodeSelector={'node-role.kubernetes.io/control-plane':''},containers=[container()]))
gateway_req=copy.deepcopy(request);gateway_req['namespace']='homelab-models'
case('retired always-on gateway no longer bypasses queue',gateway,False,gateway_req)
for field,value in [('serviceAccountName','default'),('nodeSelector',{'kubernetes.io/hostname':'talos-worker-01'})]:
 obj=copy.deepcopy(gateway);obj['spec'][field]=value;case('gateway wrong '+field,obj,False,gateway_req)
obj=copy.deepcopy(gateway);obj['metadata']['labels']['app']='other';case('gateway wrong label',obj,False,gateway_req)
obj=copy.deepcopy(gateway);obj['metadata']['ownerReferences'][0]['name']='other-abc';case('gateway wrong owner',obj,False,gateway_req)
case('gateway wrong namespace',gateway,False)
obj=copy.deepcopy(gateway);obj['metadata']['labels']['app']='wake-playground';obj['metadata']['ownerReferences'][0]['name']='wake-playground-abc';obj['spec']['serviceAccountName']='wake-playground';case('retired playground gateway no longer bypasses queue',obj,False,gateway_req)
service=dict(metadata=dict(labels={'app':'playground-router'},ownerReferences=[dict(apiVersion='apps/v1',kind='ReplicaSet',name='playground-router-abc',controller=True)]),spec=dict(serviceAccountName='playground-router',nodeSelector={'kubernetes.io/hostname':'talos-worker-01'},containers=[container()]))
case('retired playground service no longer bypasses queue',service,False,gateway_req)
obj=copy.deepcopy(service);obj['spec']['serviceAccountName']='default';obj['metadata']['labels']['app']='default';case('service under the default account',obj,False,gateway_req)
obj=copy.deepcopy(service);obj['spec']['nodeSelector']={'kubernetes.io/hostname':'talos-worker-02'};case('service off the worker',obj,False,gateway_req)
obj=copy.deepcopy(service);obj['metadata']['ownerReferences'][0]['name']='other-abc';case('service wrong owner',obj,False,gateway_req)
case('service wrong namespace',service,False)
filler=dict(metadata=dict(name='ai-resource-filler',labels={'app':'ai-maintenance'}),spec=dict(serviceAccountName='default',nodeSelector={'kubernetes.io/hostname':'talos-worker-01'},containers=[container('3','32Mi')]))
admin_req=copy.deepcopy(gateway_req);admin_req['userInfo']=dict(username='admin',groups=['system:masters','system:authenticated'])
case('maintenance filler placed by cluster-admin is operational',filler,True,admin_req)
case('maintenance filler without the admin group is compute',filler,False,gateway_req)
obj=copy.deepcopy(filler);obj['metadata']['name']='other';case('admin cannot bypass with another name',obj,False,admin_req)
obj=copy.deepcopy(filler);obj['metadata']['labels']['app']='other';case('admin cannot bypass with another label',obj,False,admin_req)
case('maintenance filler wrong namespace',filler,False,dict(admin_req,namespace='homelab-jobs'))
for name in ('ai-snapshot','ai-isolated-restore'):
 obj=copy.deepcopy(filler);obj['metadata']['name']=name;case('backup rehearsal '+name+' placed by cluster-admin is operational',obj,True,admin_req)
 case('backup rehearsal '+name+' without the admin group is compute',obj,False,gateway_req)
 labelled=copy.deepcopy(obj);labelled['metadata']['labels'].update(base['metadata']['labels']);case('backup rehearsal '+name+' must stay outside queue',labelled,False,admin_req)

queue_key = 'kueue.x-k8s.io/queue-name'
priority_key = 'kueue.x-k8s.io/priority-class'
legacy_key = 'kueue.x-k8s.io/workload-priority-class'
standard = copy.deepcopy(base)
standard['metadata']['labels'][legacy_key] = standard['metadata']['labels'].pop(priority_key)
del standard['spec']['priorityClassName']
case('legacy standard producers remain admitted during transition', standard, True)
standard['metadata']['labels'][priority_key] = 'homelab-interactive'
case('standard queue rejects real priority escalation despite allowed legacy label', standard, False)
runner = copy.deepcopy(base)
runner['metadata']['labels'][queue_key] = 'ci'
runner_req = dict(request, namespace='arc-runners',
                  userInfo=dict(username='system:serviceaccount:arc-systems:arc-gha-runner-scale-set-controller'))
case('ARC standard runner', runner, True, runner_req)
runner['metadata']['labels'][priority_key] = 'homelab-interactive'
case('ARC interactive class rejected', runner, False, runner_req)
suites = []


def suite(name):
    policy = policies[name]
    suites.append(dict(variables=policy.get('variables', []),
                       validations=policy['validations'], cases=cases.copy()))
    cases.clear()


suite('homelab-compute-admission')
app_request = dict(request, namespace='homelab-services')
replicaset_controller = dict(username='system:serviceaccount:kube-system:replicaset-controller')
deployment_controller = dict(username='system:serviceaccount:kube-system:deployment-controller')
release = dict(username='system:serviceaccount:argocd:argocd-application-controller')
kueue = dict(username='system:serviceaccount:kueue-system:kueue-controller-manager')


def app_pod(app, interactive=True):
    labels = {'app': app, queue_key: 'homelab-interactive' if interactive else 'homelab-background',
              priority_key: 'homelab-interactive' if interactive else 'homelab-compute'}
    owner = dict(apiVersion='apps/v1', kind='ReplicaSet', name=app + '-hash', controller=True)
    return dict(metadata=dict(labels=labels, ownerReferences=[owner]),
                spec=dict(serviceAccountName=app, priorityClassName='homelab-nonpreempting', preemptionPolicy='Never',
                          schedulingGates=[dict(name='kueue.x-k8s.io/admission')], containers=[container()]))


pod_request = dict(app_request, userInfo=replicaset_controller)
for name in ('open-webui', 'litellm', 'gemini-studio', 'gemini-generation', 'gemini-sync', 'gemini-compression'):
    pod = app_pod(name, interactive=name not in ('gemini-sync', 'gemini-compression'))
    case(f'{name} is admitted with its assigned identity', pod, True, pod_request)
    case(f'{name} Pod identity and owner are insufficient from an untrusted actor', pod, False, app_request)
    for field, value in (('serviceAccountName', 'default'), ('nodeName', 'talos-worker-02'),
                         ('priorityClassName', 'system-node-critical'), ('preemptionPolicy', 'PreemptLowerPriority'),
                         ('schedulingGates', []), ('containers', [container(cpu='0')])):
        invalid = copy.deepcopy(pod)
        invalid['spec'][field] = value
        case(f'{name} rejects invalid {field}', invalid, False, pod_request)
    unassigned = copy.deepcopy(pod)
    del unassigned['metadata']['labels'][priority_key]
    case(f'{name} rejects a missing workload class', unassigned, False, pod_request)
    unassigned['metadata']['labels'] = {'app': name}
    case(f'{name} may start unqueued before activation or after rollback', unassigned, True, pod_request)
    case(f'{name} cannot become queued through an in-place edit', pod, False,
         dict(pod_request, operation='UPDATE'), unassigned)
    admitted = copy.deepcopy(pod)
    admitted['spec']['schedulingGates'] = []
    case(f'{name} Kueue may release its admission gate', admitted, True,
         dict(app_request, operation='UPDATE', userInfo=kueue), pod)
    case(f'{name} rejects untrusted gate removal', admitted, False,
         dict(app_request, operation='UPDATE'), pod)
    invalid = copy.deepcopy(pod)
    invalid['metadata']['annotations'] = {'kueue.x-k8s.io/prebuilt-workload-name': 'other'}
    case(f'{name} cannot attach itself to another reservation', invalid, False, pod_request)

case('background identity cannot go interactive', app_pod('gemini-compression'), False, pod_request)
case('gateway cannot enter compute', app_pod('gemini-gateway'), False, pod_request)
case('system Pod stays outside compute', dict(metadata=dict(labels={'app': 'gemini-gateway'}),
                                              spec=dict(containers=[container()])), True, app_request)
suite('homelab-app-pod-admission')

for name in ('open-webui', 'litellm', 'gemini-studio', 'gemini-compression'):
    pod = app_pod(name, interactive=name != 'gemini-compression')
    del pod['metadata']['ownerReferences']
    deployment = dict(metadata=dict(name=name, labels=pod['metadata']['labels']), spec=dict(replicas=1, template=pod))
    case(f'{name} release identity may deploy queued compute', deployment, True, dict(app_request, userInfo=release))
    case(f'{name} untrusted actor cannot deploy queued compute', deployment, False, app_request)
    case(f'{name} controller may update replicas without editing priority or template', deployment, True,
         dict(app_request, operation='UPDATE'), deployment)
    previous = copy.deepcopy(deployment)
    previous['spec']['replicas'] = 0
    rollback = copy.deepcopy(previous)
    rollback['metadata']['labels'] = {'app': name}
    rollback['spec']['template']['metadata']['labels'] = {'app': name}
    case(f'{name} release can revert queue changes while stopped', rollback, True,
         dict(app_request, operation='UPDATE', userInfo=release), previous)
    case(f'{name} untrusted rollout cannot bypass established queue admission', rollback, False,
         dict(app_request, operation='UPDATE'), previous)
    case(f'{name} release cannot revert queue participation and cut service in one operation', rollback, False,
         dict(app_request, operation='UPDATE', userInfo=release), deployment)
coordinator = dict(app_request, operation='UPDATE',
                   userInfo=dict(username='system:serviceaccount:homelab-platform:retained-host-coordinator'))
pod = app_pod('open-webui')
del pod['metadata']['ownerReferences']
pod['spec']['nodeSelector'] = {
    'homelab.tfdraw.dev/stateless-compute': 'true',
    'homelab.tfdraw.dev/llm-chat-owner': 'true',
}
previous = dict(metadata=dict(name='open-webui', labels=pod['metadata']['labels'].copy()),
                spec=dict(replicas=0, template=pod))
started = copy.deepcopy(previous)
started['spec']['replicas'] = 1
started['spec']['template']['spec']['nodeSelector']['kubernetes.io/hostname'] = 'talos-worker-02'
case('coordinator can pin a stopped grouped Chat to its retained worker', started, True, coordinator, previous)
mutated = copy.deepcopy(started)
mutated['spec']['template']['metadata']['labels']['kueue.x-k8s.io/managed'] = 'true'
mutated['spec']['template']['metadata']['annotations'] = {'kueue.x-k8s.io/pod-suspending-parent': 'deployment'}
case('Deployment webhook markers may default during the first Chat startup', mutated, True, coordinator, previous)
mutated['spec']['template']['metadata']['annotations']['arbitrary'] = 'unexpected'
case('coordinator cannot change unrelated template metadata while pinning Chat', mutated, False, coordinator, previous)
case('an untrusted actor cannot pin grouped Chat at startup', started, False,
     dict(app_request, operation='UPDATE'), previous)
for field, value in (
        ('nodeSelector', {'kubernetes.io/hostname': 'talos-worker-02'}),
        ('nodeSelector', {**pod['spec']['nodeSelector'], 'kubernetes.io/hostname': 'other'}),
        ('containers', [container('2')]),
        ('nodeName', 'talos-worker-01'),
):
    altered = copy.deepcopy(started)
    altered['spec']['template']['spec'][field] = value
    case(f'coordinator cannot change Chat startup {field} to {value}', altered, False, coordinator, previous)
altered = copy.deepcopy(started)
altered['spec']['replicas'] = 2
case('coordinator cannot pin two copies of grouped Chat', altered, False, coordinator, previous)
case('coordinator cannot repin a running grouped Chat', started, False, coordinator,
     dict(previous, spec=dict(previous['spec'], replicas=1)))
for name in ('gemini-studio', 'gemini-generation'):
    pod = app_pod(name)
    del pod['metadata']['ownerReferences']
    pod['spec']['nodeSelector'] = {
        'homelab.tfdraw.dev/stateless-compute': 'true',
        'homelab.tfdraw.dev/gemini-studio-owner': 'true',
    }
    previous = dict(metadata=dict(name=name, labels=pod['metadata']['labels'].copy()),
                    spec=dict(replicas=0, template=pod))
    started = copy.deepcopy(previous)
    started['spec']['replicas'] = 1
    started['spec']['template']['spec']['nodeSelector']['kubernetes.io/hostname'] = 'talos-worker-02'
    started['spec']['template']['metadata']['annotations'] = {
        'homelab.tfdraw.dev/gemini-owner-generation': 'e10eadff-e67a-4a3d-9fc3-18afec199e88',
        'homelab.tfdraw.dev/gemini-previous-generation': '',
        'kueue.x-k8s.io/pod-suspending-parent': 'deployment',
    }
    case(f'coordinator may start fenced {name} on its retained worker', started, True, coordinator, previous)
    case(f'untrusted user cannot start fenced {name}', started, False,
         dict(app_request, operation='UPDATE'), previous)
    altered = copy.deepcopy(started)
    altered['spec']['template']['metadata']['annotations']['homelab.tfdraw.dev/gemini-owner-generation'] = ''
    case(f'{name} requires a valid owner generation', altered, False, coordinator, previous)
    altered = copy.deepcopy(started)
    altered['spec']['template']['metadata']['annotations']['arbitrary'] = 'unexpected'
    case(f'coordinator cannot change unrelated {name} annotations', altered, False, coordinator, previous)
    altered = copy.deepcopy(started)
    altered['spec']['template']['spec']['containers'] = [container('2')]
    case(f'coordinator cannot change {name} container resources', altered, False, coordinator, previous)
suite('homelab-app-deployment-admission')

owner = dict(apiVersion='apps/v1', kind='Deployment', name='open-webui', controller=True)
replicaset = dict(metadata=dict(name='open-webui-hash', ownerReferences=[owner]),
                  spec=dict(template=app_pod('open-webui')))
case('Deployment controller can create queued ReplicaSet', replicaset, True,
     dict(app_request, userInfo=deployment_controller))
case('forged ReplicaSet with valid Deployment owner rejected', replicaset, False, app_request)
suite('homelab-app-replicaset-admission')

workload = dict(spec=dict(queueName='homelab-interactive', priority=1000))
case('direct Workload forgery rejected', workload, False, app_request)
case('Kueue-generated Workload', workload, True, dict(app_request, userInfo=kueue))
suite('homelab-compute-workloads')
case('direct binding rejected', {}, False, app_request)
case('scheduler binding', {}, True, dict(app_request, userInfo=dict(username='system:kube-scheduler')))
suite('homelab-compute-bindings')
dispatcher = dict(app_request, userInfo=dict(username='system:serviceaccount:homelab-platform:gemini-dispatcher'))
job_policy = 'homelab-gemini-job-admission'
role = 'gemini-compression'
batch_labels = {'app': role, queue_key: 'homelab-background', priority_key: 'homelab-compute'}
batch_job = dict(metadata=dict(name=role + '-stable-id', labels=batch_labels),
                 spec=dict(suspend=True, parallelism=1, completions=1, backoffLimit=0,
                           activeDeadlineSeconds=600, ttlSecondsAfterFinished=900,
                           template=dict(metadata=dict(labels={'app': role}),
                                         spec=dict(serviceAccountName=role, restartPolicy='Never',
                                                   priorityClassName='homelab-nonpreempting',
                                                   nodeSelector={'homelab.tfdraw.dev/stateless-compute': 'true'},
                                                   containers=[container()]))))
ordinary_job = dict(metadata=dict(name='fixture'), spec=dict(template=dict(spec=dict(containers=[container()]))))
case('ordinary unlabeled Job remains operational', ordinary_job, True, app_request)
case('Gemini dispatcher cannot submit before Job rollout', batch_job, False, dispatcher)
started = copy.deepcopy(batch_job)
started['spec']['suspend'] = False
started['spec']['template']['spec']['nodeSelector']['kubernetes.io/hostname'] = 'talos-worker-02'
kueue_update = dict(app_request, operation='UPDATE', userInfo=kueue)
case('disabling new submissions permits previously admitted work to drain', started, True, kueue_update, batch_job)
suite(job_policy)

policies[job_policy] = render_policies('--set', 'geminiJobs.enabled=true')[job_policy]
case('trusted compression submits one explicitly suspended Job', batch_job, True, dispatcher)
sync_job = copy.deepcopy(batch_job)
sync_job['metadata']['name'] = 'gemini-sync-stable-id'
sync_job['metadata']['labels']['app'] = 'gemini-sync'
sync_job['spec']['template']['metadata']['labels']['app'] = 'gemini-sync'
sync_job['spec']['template']['spec']['serviceAccountName'] = 'gemini-sync'
case('trusted sync uses its own identity', sync_job, True, dispatcher)
case('untrusted writer cannot submit matching Job', batch_job, False, app_request)
case('dispatcher cannot submit unqueued work', ordinary_job, False, dispatcher)
case('queued Job cannot run in another namespace', batch_job, False, dict(dispatcher, namespace='homelab-jobs'))
case('Kueue may select a worker and unsuspend', started, True, kueue_update, batch_job)
case('dispatcher may not unsuspend its own Job', started, False, dict(dispatcher, operation='UPDATE'), batch_job)
for field, value in (('suspend', False), ('parallelism', 2), ('completions', 2), ('backoffLimit', 1),
                     ('activeDeadlineSeconds', 901), ('ttlSecondsAfterFinished', 299), ('managedBy', 'example.com/controller'),
                     ('manualSelector', True)):
    invalid = copy.deepcopy(batch_job)
    invalid['spec'][field] = value
    case(f'Gemini Job rejects invalid {field}', invalid, False, dispatcher)
for field, value in (('serviceAccountName', 'default'), ('nodeName', 'talos-worker-02'), ('schedulerName', 'other'),
                     ('restartPolicy', 'OnFailure'), ('automountServiceAccountToken', True), ('containers', [container(cpu='0')]),
                     ('nodeSelector', {'kubernetes.io/hostname': 'talos-worker-02'})):
    invalid = copy.deepcopy(batch_job)
    invalid['spec']['template']['spec'][field] = value
    case(f'Gemini Job rejects invalid Pod {field}', invalid, False, dispatcher)
for field, value in ((priority_key, 'homelab-interactive'), (queue_key, 'homelab-interactive'),
                     ('kueue.x-k8s.io/prebuilt-workload-name', 'another')):
    invalid = copy.deepcopy(batch_job)
    invalid['metadata']['labels'][field] = value
    case(f'Gemini Job denies label {field}={value}', invalid, False, dispatcher)
invalid = copy.deepcopy(batch_job)
invalid['spec']['template']['metadata']['labels'][queue_key] = 'homelab-background'
case('Gemini Job cannot enroll both Job and Pod', invalid, False, dispatcher)
stripped = copy.deepcopy(batch_job)
stripped['metadata']['labels'] = {}
case('queue and priority cannot be stripped on update', stripped, False, kueue_update, batch_job)
suite(job_policy)

batch_pod = copy.deepcopy(batch_job['spec']['template'])
batch_pod['metadata']['ownerReferences'] = [
    dict(apiVersion='batch/v1', kind='Job', name='gemini-compression-stable-id', controller=True),
]
job_controller = dict(app_request, userInfo=dict(username='system:serviceaccount:kube-system:job-controller'))
case('Job controller creates its admitted worker Pod', batch_pod, True, job_controller)
case('forged Job-owned Pod cannot use dedicated worker identity', batch_pod, False, dispatcher)
invalid = copy.deepcopy(batch_pod)
invalid['metadata']['ownerReferences'][0]['name'] = 'gemini-sync-wrong-role'
case('Job controller must preserve worker identity', invalid, False, job_controller)
suite('homelab-gemini-job-pod-admission')

headroom_policies = render_policies('--set', 'interactiveHeadroom.flavorsEnabled=true')
policies.update({
    name: policy for name, policy in headroom_policies.items()
    if name.startswith('homelab-interactive-headroom-')
})
marker = {'key': 'homelab.tfdraw.dev/interactive-headroom',
          'operator': 'Equal', 'value': 'true', 'effect': 'NoSchedule'}
wildcards = [{'operator': 'Exists'}, {'key': '', 'operator': 'Exists', 'effect': 'NoSchedule'}]
unrelated = [{'key': 'node.kubernetes.io/not-ready', 'operator': 'Exists', 'effect': 'NoExecute'},
             {'operator': 'Exists', 'effect': 'NoExecute'}]

protected_pod = app_pod('open-webui')
protected_pod['spec']['tolerations'] = [marker, *unrelated]
case('interactive ReplicaSet controller may create the exact Pod marker', protected_pod, True, pod_request)
case('untrusted user cannot create a Pod with the exact marker and forged owner', protected_pod, False, app_request)
changed = copy.deepcopy(protected_pod)
changed['spec']['schedulingGates'] = []
case('Kueue can remove the admission gate without removing the exact marker', changed, True, kueue_update, protected_pod)
plain = copy.deepcopy(protected_pod)
del plain['spec']['tolerations']
case('an UPDATE cannot introduce the reserved marker', protected_pod, False, kueue_update, plain)
for toleration in (marker, *wildcards, dict(marker, effect='')):
    bad = copy.deepcopy(runner)
    bad['metadata']['labels'][priority_key] = 'homelab-compute'
    bad['spec']['tolerations'] = [toleration]
    case('ordinary ARC runner cannot use matching toleration', bad, False, runner_req)
    without = copy.deepcopy(bad)
    without['spec']['tolerations'] = unrelated
    case('ordinary ARC runner may use unrelated tolerations', without, True, runner_req)
    case('ARC update cannot add a protected match', bad, False, dict(runner_req, operation='UPDATE'), without)
    bad = copy.deepcopy(protected_pod)
    bad['spec']['serviceAccountName'] = 'default'
    case('wrong service account cannot use a matching toleration', bad, False, pod_request)
for toleration in wildcards:
    bad = copy.deepcopy(protected_pod)
    bad['spec']['tolerations'].append(toleration)
    case('interactive Pod may not carry an additional wildcard match', bad, False, pod_request)
suite('homelab-interactive-headroom-pods')

foreground = copy.deepcopy(protected_pod)
del foreground['metadata']['ownerReferences']
deploy = dict(metadata=dict(name='open-webui', labels=foreground['metadata']['labels']),
              spec=dict(replicas=1, template=foreground))
case('Argo CD may set the exact marker on an interactive Deployment', deploy, True, dict(app_request, userInfo=release))
case('untrusted Deployment submitter cannot set the marker', deploy, False, app_request)
without = copy.deepcopy(deploy)
without['spec']['template']['spec']['tolerations'] = unrelated
case('untrusted UPDATE cannot add the Deployment marker', deploy, False,
     dict(app_request, operation='UPDATE'), without)
case('trusted UPDATE may add the Deployment marker', deploy, True,
     dict(app_request, operation='UPDATE', userInfo=release), without)
scaled = copy.deepcopy(deploy)
scaled['spec']['replicas'] = 0
case('scale UPDATE retains the existing marker', scaled, True, dict(app_request, operation='UPDATE'), deploy)
bad = copy.deepcopy(deploy)
bad['spec']['template']['spec']['tolerations'] = wildcards
case('trusted release cannot smuggle wildcard matches', bad, False, dict(app_request, userInfo=release))
suite('homelab-interactive-headroom-deployments')
rs = copy.deepcopy(deploy)
rs['metadata']['ownerReferences'] = [
    dict(apiVersion='apps/v1', kind='Deployment', name='open-webui', controller=True),
]
case('Deployment controller may create its protected ReplicaSet', rs, True,
     dict(app_request, userInfo=deployment_controller))
case('untrusted actor cannot create a protected ReplicaSet with a forged owner', rs, False, app_request)
suite('homelab-interactive-headroom-replicasets')

for toleration in (marker, *wildcards):
    bad = copy.deepcopy(batch_job)
    bad['spec']['template']['spec']['tolerations'] = [toleration]
    case('native Gemini Job cannot request a protected match before Pod creation', bad, False, dispatcher)
    case('native Job UPDATE cannot add a protected match', bad, False, kueue_update, batch_job)
case('standard native Gemini Job cannot spend protected quota and remains accepted', batch_job, True, dispatcher)
suite('homelab-interactive-headroom-jobs')
for name, podspec in (
    ('cronjobs', ('spec', 'jobTemplate', 'spec', 'template', 'spec')),
    ('workload-templates', ('spec', 'template', 'spec')),
    ('replicationcontrollers', ('spec', 'template', 'spec')),
    ('podtemplates', ('template', 'spec')),
    ('runner-scale-sets', ('spec', 'template', 'spec')),
    ('ephemeral-runner-sets', ('spec', 'ephemeralRunnerSpec', 'spec')),
    ('ephemeral-runners', ('spec', 'spec')),
    ('runner-listeners', ('spec', 'template', 'spec')),
):
    for tolerations, allowed in (([marker], False), (wildcards, False), (unrelated, True), ([], True)):
        obj = {'tolerations': tolerations}
        for field in reversed(podspec):
            obj = {field: obj}
        case(f'{name} template matches only when it has no protected toleration', obj, allowed, runner_req)
    if name == 'runner-scale-sets':
        case('ARC runner scale set listener template cannot add a wildcard',
             {'spec': {'listenerTemplate': {'spec': {'tolerations': wildcards}}}}, False, runner_req)
    suite('homelab-interactive-headroom-' + name)
Path(sys.argv[1]).write_text(json.dumps(suites))
