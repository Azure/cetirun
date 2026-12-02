// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

package helm

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"testing"

	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/engine"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/client-go/util/jsonpath"
	"sigs.k8s.io/yaml"
)

// upgradeRender renders the agent chart for an upgrade of the release
// cetirun-example, by template file.
func upgradeRender(t *testing.T, values map[string]any) map[string]string {
	t.Helper()
	chrt := testChart(t)
	prepared, err := PrepareChart(chrt, values)
	if err != nil {
		t.Fatal(err)
	}
	renderValues, err := chartutil.ToRenderValues(chrt, prepared.Values,
		chartutil.ReleaseOptions{Name: "cetirun-example", Namespace: "cetirun-example", Revision: 2, IsUpgrade: true},
		chartutil.DefaultCapabilities)
	if err != nil {
		t.Fatal(err)
	}
	rendered, err := engine.Render(chrt, renderValues)
	if err != nil {
		t.Fatal(err)
	}
	return rendered
}

// renderedObjects returns the objects of one rendered template by kind.
func renderedObjects(t *testing.T, manifest string) map[string]map[string]any {
	t.Helper()
	objects := map[string]map[string]any{}
	for _, doc := range strings.Split(manifest, "\n---") {
		var obj map[string]any
		if err := yaml.Unmarshal([]byte(doc), &obj); err != nil {
			t.Fatal(err)
		}
		if kind, _ := obj["kind"].(string); kind != "" {
			objects[kind] = obj
		}
	}
	return objects
}

// upgradeHookObjects renders the agent chart for an upgrade and returns the
// objects of its pre-upgrade hook by kind.
func upgradeHookObjects(t *testing.T, values map[string]any) map[string]map[string]any {
	t.Helper()
	objects := renderedObjects(t, upgradeRender(t, values)["cetirun/templates/pre-upgrade-hook.yaml"])
	if objects["Job"] == nil {
		t.Fatal("the agent chart renders no pre-upgrade hook Job")
	}
	return objects
}

func upgradeHookJob(t *testing.T, values map[string]any) map[string]any {
	t.Helper()
	return upgradeHookObjects(t, values)["Job"]
}

// upgradeHookScript returns the shell script of the hook Job.
func upgradeHookScript(t *testing.T, job map[string]any) string {
	t.Helper()
	container := object(array(object(object(object(job["spec"])["template"])["spec"])["containers"])[0])
	command := array(container["command"])
	script, _ := command[len(command)-1].(string)
	if script == "" {
		t.Fatal("the hook Job runs no script")
	}
	return script
}

func upgradeHookInput(typ string) map[string]any {
	input := sampleInput(typ, "openai", false)
	input["persistence"] = map[string]any{"size": "120Gi"}
	return input
}

func TestUpgradeHookHasAUsableHome(t *testing.T) {
	for _, typ := range []string{"hermes", "openclaw"} {
		t.Run(typ, func(t *testing.T) {
			spec := object(object(object(upgradeHookJob(t, upgradeHookInput(typ))["spec"])["template"])["spec"])
			containers := array(spec["containers"])
			if len(containers) != 1 {
				t.Fatalf("hook containers: %v", containers)
			}
			container := object(containers[0])
			if object(container["securityContext"])["readOnlyRootFilesystem"] != true {
				t.Fatal("the hook must keep a read-only root filesystem")
			}
			home := ""
			for _, item := range array(container["env"]) {
				if object(item)["name"] == "HOME" {
					home, _ = object(item)["value"].(string)
				}
			}
			if home == "" {
				t.Fatal("the hook does not set HOME; the image user's home directory is /dev/null")
			}
			mounted := ""
			for _, item := range array(container["volumeMounts"]) {
				if object(item)["mountPath"] == home {
					mounted, _ = object(item)["name"].(string)
				}
			}
			writable := false
			for _, item := range array(spec["volumes"]) {
				volume := object(item)
				_, emptyDir := volume["emptyDir"]
				writable = writable || (mounted != "" && volume["name"] == mounted && emptyDir)
			}
			if !writable {
				t.Fatalf("HOME %q of the hook is not a writable emptyDir", home)
			}
		})
	}
}

func TestUpgradeHookCanWaitForTheDeletion(t *testing.T) {
	objects := upgradeHookObjects(t, upgradeHookInput("hermes"))
	job := objects["Job"]
	script := upgradeHookScript(t, job)
	name := regexp.MustCompile(`STS_NAME="([^"]+)"`).FindStringSubmatch(script)
	if name == nil {
		t.Fatal("the hook script names no StatefulSet")
	}
	// kubectl delete waits with a list and a watch that select this name. The
	// hook also reads the StatefulSet's Pod, for where it keeps HOME, and the
	// claim that the chart creates, for whether an upgrade deletes it.
	rules := array(object(objects["Role"])["rules"])
	if len(rules) != 3 {
		t.Fatalf("hook Role rules: %v", rules)
	}
	rule := object(rules[0])
	verbs := map[string]bool{}
	for _, verb := range array(rule["verbs"]) {
		text, _ := verb.(string)
		verbs[text] = true
	}
	if !reflect.DeepEqual(array(rule["resources"]), []any{"statefulsets"}) ||
		!reflect.DeepEqual(array(rule["resourceNames"]), []any{name[1]}) ||
		len(verbs) != 4 || !verbs["get"] || !verbs["list"] || !verbs["watch"] || !verbs["delete"] {
		t.Fatalf("the hook Role must allow get, list, watch, and delete of %s only: %v", name[1], rule)
	}
	pods := object(rules[1])
	if !reflect.DeepEqual(array(pods["apiGroups"]), []any{""}) || !reflect.DeepEqual(array(pods["resources"]), []any{"pods"}) ||
		!reflect.DeepEqual(array(pods["resourceNames"]), []any{name[1] + "-0"}) ||
		!reflect.DeepEqual(array(pods["verbs"]), []any{"get"}) {
		t.Fatalf("the hook Role must allow get of the Pod %s-0 only: %v", name[1], pods)
	}
	claims := object(rules[2])
	if !reflect.DeepEqual(array(claims["apiGroups"]), []any{""}) ||
		!reflect.DeepEqual(array(claims["resources"]), []any{"persistentvolumeclaims"}) ||
		!reflect.DeepEqual(array(claims["resourceNames"]), []any{name[1] + "-data", "data-" + name[1] + "-0"}) ||
		!reflect.DeepEqual(array(claims["verbs"]), []any{"get"}) {
		t.Fatalf("the hook Role must allow get of the claims %s-data and data-%s-0 only: %v", name[1], name[1], claims)
	}
	deadline, _ := object(job["spec"])["activeDeadlineSeconds"].(float64)
	wait := regexp.MustCompile(`kubectl delete statefulset .*--timeout=(\d+)s`).FindStringSubmatch(script)
	if wait == nil {
		t.Fatal("the orphan delete has no timeout")
	}
	seconds, _ := strconv.Atoi(wait[1])
	if seconds <= 0 || float64(seconds) >= deadline {
		t.Fatalf("delete timeout %ds must be below the Job deadline %vs", seconds, deadline)
	}
}

// The hook may read each claim that can hold HOME: the chart's own claim, the
// claim of the claim template, and an existing claim, each once.
func TestUpgradeHookMayReadTheClaimsThatCanHoldHome(t *testing.T) {
	for _, tc := range []struct {
		existingClaim string
		names         []any
	}{
		{"", []any{"cetirun-example-data", "data-cetirun-example-0"}},
		{"home-example", []any{"cetirun-example-data", "data-cetirun-example-0", "home-example"}},
		{"cetirun-example-data", []any{"cetirun-example-data", "data-cetirun-example-0"}},
	} {
		t.Run(tc.existingClaim, func(t *testing.T) {
			input := upgradeHookInput("hermes")
			if tc.existingClaim != "" {
				object(input["persistence"])["existingClaim"] = tc.existingClaim
			}
			rules := array(object(upgradeHookObjects(t, input)["Role"])["rules"])
			if names := array(object(rules[2])["resourceNames"]); !reflect.DeepEqual(names, tc.names) {
				t.Fatalf("claims the hook may read: %v, want %v", names, tc.names)
			}
		})
	}
}

// The fields of the live StatefulSet and of its Pod of ordinal zero that a
// case of TestUpgradeHookScript sets (liveObjects).
const (
	liveServiceName  = "serviceName"
	liveSelectorName = "selector app.kubernetes.io/name"
	liveInstance     = "selector app.kubernetes.io/instance"
	livePolicy       = "podManagementPolicy"
	// liveClaimNames are the names of the claim templates, separated by spaces.
	liveClaimNames = "claim template names"
	liveClass      = "claim template storageClassName"
	liveAccessMode = "claim template accessMode"
	liveSize       = "claim template size"
	// livePodHome is the Pod and the claim that it mounts as HOME,
	// "<pod>/<claim>": "" for no Pod, and "<pod>/" for HOME in an emptyDir.
	livePodHome = "Pod HOME"
	// upgradeHookDeleting is the deletionTimestamp of a claim that is being deleted.
	upgradeHookDeleting = "2026-11-29T06:00:00Z"
	// upgradeHookDroppedMessage is what the hook says about the claim of the
	// chart, cetirun-example-data, when the new values do not create it and Helm
	// does not keep it: Helm deletes it if the release's last revision has it,
	// whatever release its annotations name now.
	upgradeHookDroppedMessage = "The claim cetirun-example-data exists, and the new values do not create it. If this " +
		"release created the claim, the upgrade\ndeletes it with its files, also when a restore dropped or changed its " +
		"Helm annotations. Before the upgrade runs\nagain, set back the persistence values that create it, or first " +
		"keep the claim out of the deletions of Helm:\n" +
		"kubectl annotate pvc cetirun-example-data -n cetirun-example helm.sh/resource-policy=keep --overwrite\n"
	// upgradeHookHeldBackMessage is what the hook says, for a changed selector,
	// about the running Pod whose HOME claim the new StatefulSet mounts, while the
	// claim of the chart stops the upgrade: it holds back how to replace the Pod.
	upgradeHookHeldBackMessage = "HOME of the running Pod is in the claim data-cetirun-example-0, which the new " +
		"StatefulSet mounts too. While the claim\ncetirun-example-data stops the upgrade, do not delete the Pod: no " +
		"upgrade could create it again, and the Agent would stay\nstopped. When that claim no longer stops the upgrade, " +
		"run the upgrade again for the next step.\n"
)

// upgradeHookTakeoverMessage is what the hook says when the new values keep
// HOME in the claim template, while the running Pod keeps it in claim, or in an
// emptyDir for "": the new StatefulSet could not take that Pod over. found tells
// whether the StatefulSet exists.
func upgradeHookTakeoverMessage(claim string, found bool) string {
	home := "an emptyDir"
	move := "Or move HOME to the claim template. First copy the files that you need out of the Pod: an emptyDir ends\n" +
		"with its Pod.\n"
	if claim != "" {
		home = "the claim " + claim
		move = "Or move HOME to the claim template. First, while the Pod still mounts the claim " + claim + ", copy the\n" +
			"files that you need out of the Pod, and check that the claim has no deletionTimestamp: a claim that is\n" +
			"being deleted goes once no Pod mounts it, and with the reclaim policy Delete, so does its disk:\n" +
			"kubectl get pvc " + claim + " -n cetirun-example -o jsonpath='{.metadata.deletionTimestamp}'\n"
	}
	// Without the StatefulSet, a suspension does not stop the Pod; only its deletion does.
	stop := "Then delete the Pod, which no StatefulSet stops, also while the Agent is suspended:\n" +
		"kubectl delete pod cetirun-example-0 -n cetirun-example\n" +
		"The next upgrade creates the StatefulSet, and its Pod has HOME in the claim data-cetirun-example-0, without the\n" +
		"files of the running one.\nSo the upgrade stops before Helm changes anything.\n"
	if found {
		stop = "Then suspend the Agent, which stops the Pod, and resume it once it is suspended: the upgrade of the\n" +
			"resume runs while no Pod runs, and the next Pod has HOME in the claim data-cetirun-example-0, without the files " +
			"of\nthe running one.\nSo the upgrade stops before the hook or Helm changes anything.\n"
	}
	return "The running Pod cetirun-example-0 keeps HOME in " + home + ", and the claim template of the new\n" +
		"StatefulSet would give it the claim data-cetirun-example-0. Kubernetes does not change the volumes of a " +
		"running Pod,\nso the new StatefulSet could not take the Pod over, and its rollout would stop. Set back the " +
		"persistence\nvalues that keep HOME in " + home + ".\n" + move + stop
}

// hookClaim is a PVC of the namespace: the release that created it, its
// helm.sh/resource-policy, and its deletionTimestamp, each empty for none.
type hookClaim struct {
	release, policy, deleting string
}

// claimObject returns the PVC name as Kubernetes keeps it, with the metadata
// that Helm writes on the objects of a release.
func claimObject(name string, claim hookClaim) map[string]any {
	metadata := map[string]any{"name": name, "namespace": "cetirun-example"}
	annotations := map[string]any{}
	if claim.release != "" {
		annotations["meta.helm.sh/release-name"] = claim.release
		annotations["meta.helm.sh/release-namespace"] = "cetirun-example"
		metadata["labels"] = map[string]any{"app.kubernetes.io/managed-by": "Helm"}
	}
	if claim.policy != "" {
		annotations["helm.sh/resource-policy"] = claim.policy
	}
	if len(annotations) > 0 {
		metadata["annotations"] = annotations
	}
	if claim.deleting != "" {
		metadata["deletionTimestamp"] = claim.deleting
		metadata["finalizers"] = []any{"kubernetes.io/pvc-protection"}
	}
	return map[string]any{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": metadata,
		"spec": map[string]any{"accessModes": []any{"ReadWriteOnce"},
			"resources": map[string]any{"requests": map[string]any{"storage": "120Gi"}}}}
}

// podHome returns the claim that a Pod mounts as HOME, or "" for none.
func podHome(pod map[string]any) string {
	for _, item := range array(object(pod["spec"])["volumes"]) {
		if volume := object(item); volume["name"] == "data" {
			return text(object(volume["persistentVolumeClaim"])["claimName"])
		}
	}
	return ""
}

// mountedClaims returns the claim that the Pod mounts as HOME, as Kubernetes
// keeps it. Helm created the chart's own claim, <name>-data, so it carries the
// release; the claim of a claim template or an existing claim does not.
func mountedClaims(pod map[string]any) map[string]hookClaim {
	claims := map[string]hookClaim{}
	if home := podHome(pod); home != "" {
		claim := hookClaim{}
		if home == strings.TrimSuffix(text(object(pod["metadata"])["name"]), "-0")+"-data" {
			claim.release = "cetirun-example"
		}
		claims[home] = claim
	}
	return claims
}

// upgradeStatefulSet returns the StatefulSet that the agent chart renders for
// an upgrade with values.
func upgradeStatefulSet(t *testing.T, values map[string]any) map[string]any {
	t.Helper()
	sts := renderedObjects(t, upgradeRender(t, values)["cetirun/templates/statefulset.yaml"])["StatefulSet"]
	if sts == nil {
		t.Fatal("the agent chart renders no StatefulSet")
	}
	return sts
}

// copyObject returns a deep copy of a decoded object.
func copyObject(t *testing.T, value map[string]any) map[string]any {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	var copied map[string]any
	if err := json.Unmarshal(raw, &copied); err != nil {
		t.Fatal(err)
	}
	return copied
}

// setVolume puts the volume in place of the Pod's volume of its name, or adds it.
func setVolume(pod, volume map[string]any) {
	spec := ensureObject(pod, "spec")
	volumes := array(spec["volumes"])
	for i, item := range volumes {
		if object(item)["name"] == volume["name"] {
			volumes[i] = volume
			return
		}
	}
	spec["volumes"] = append(volumes, volume)
}

// liveObjects returns the StatefulSet that Kubernetes keeps when Helm applies
// the rendered one, with the API's default podManagementPolicy and the size of
// each claim template in the canonical form of a quantity, and its Pod of
// ordinal zero: with the labels of its template, and the claim of its claim
// template or else the volume of its template. Then it sets the fields that
// live names; a selector also gives its labels to the template and the Pod,
// which a StatefulSet with that selector created.
func liveObjects(t *testing.T, rendered map[string]any, live map[string]string) (map[string]any, map[string]any) {
	t.Helper()
	sts := copyObject(t, rendered)
	spec := object(sts["spec"])
	if text(spec["podManagementPolicy"]) == "" {
		spec["podManagementPolicy"] = "OrderedReady"
	}
	for _, item := range array(spec["volumeClaimTemplates"]) {
		requests := object(object(object(object(item)["spec"])["resources"])["requests"])
		size, err := resource.ParseQuantity(text(requests["storage"]))
		if err != nil {
			t.Fatal(err)
		}
		requests["storage"] = size.String()
	}
	name := text(object(sts["metadata"])["name"])
	template := object(spec["template"])
	if name == "" || text(spec["serviceName"]) == "" || len(object(object(spec["selector"])["matchLabels"])) == 0 {
		t.Fatalf("unexpected rendered StatefulSet: %v", spec)
	}
	pod := copyObject(t, map[string]any{"apiVersion": "v1", "kind": "Pod", "metadata": template["metadata"],
		"spec": map[string]any{"volumes": object(template["spec"])["volumes"]}})
	metadata := ensureObject(pod, "metadata")
	metadata["name"], metadata["namespace"] = name+"-0", "cetirun-example"
	for _, item := range array(spec["volumeClaimTemplates"]) {
		claim := text(object(object(item)["metadata"])["name"])
		setVolume(pod, map[string]any{"name": claim,
			"persistentVolumeClaim": map[string]any{"claimName": claim + "-" + name + "-0"}})
	}
	known := []string{liveServiceName, liveSelectorName, liveInstance, livePolicy, liveClaimNames, liveClass,
		liveAccessMode, liveSize, livePodHome}
	for key := range live {
		if !slices.Contains(known, key) {
			t.Fatalf("unknown live field %q", key)
		}
	}
	for _, key := range known {
		value, ok := live[key]
		if !ok {
			continue
		}
		switch key {
		case liveServiceName:
			spec["serviceName"] = value
		case liveSelectorName, liveInstance:
			label := "app.kubernetes.io/name"
			if key == liveInstance {
				label = "app.kubernetes.io/instance"
			}
			ensureObject(ensureObject(spec, "selector"), "matchLabels")[label] = value
			ensureObject(ensureObject(template, "metadata"), "labels")[label] = value
			ensureObject(metadata, "labels")[label] = value
		case livePolicy:
			spec["podManagementPolicy"] = value
		case liveClaimNames:
			var claims []any
			for _, claimName := range strings.Fields(value) {
				claim := map[string]any{"metadata": map[string]any{"name": claimName},
					"spec": map[string]any{"accessModes": []any{"ReadWriteOnce"},
						"resources": map[string]any{"requests": map[string]any{"storage": "120Gi"}}}}
				for _, item := range array(spec["volumeClaimTemplates"]) {
					if text(object(object(item)["metadata"])["name"]) == claimName {
						claim = object(item)
					}
				}
				claims = append(claims, claim)
			}
			delete(spec, "volumeClaimTemplates")
			if len(claims) > 0 {
				spec["volumeClaimTemplates"] = claims
			}
		case liveClass, liveAccessMode, liveSize:
			claims := array(spec["volumeClaimTemplates"])
			if len(claims) == 0 {
				t.Fatalf("%s without a claim template", key)
			}
			claim := ensureObject(object(claims[0]), "spec")
			switch key {
			case liveClass:
				claim["storageClassName"] = value
			case liveAccessMode:
				claim["accessModes"] = []any{value}
			default:
				ensureObject(ensureObject(claim, "resources"), "requests")["storage"] = value
			}
		case livePodHome:
			podName, claim, _ := strings.Cut(value, "/")
			if podName == "" {
				pod = nil
				continue
			}
			metadata["name"] = podName
			volume := map[string]any{"name": "data", "emptyDir": map[string]any{}}
			if claim != "" {
				volume = map[string]any{"name": "data", "persistentVolumeClaim": map[string]any{"claimName": claim}}
			}
			setVolume(pod, volume)
		}
	}
	return sts, pod
}

func shellQuote(value string) string {
	return "'" + strings.ReplaceAll(value, "'", `'\''`) + "'"
}

// fakeKubectlDir names, in the environment of the hook, the directory of the
// objects that the fake kubectl answers from.
const fakeKubectlDir = "CETIRUN_TEST_FAKE_KUBECTL"

// TestUpgradeHookFakeKubectl is the kubectl of TestUpgradeHookScript: the test
// binary runs it as a helper process, with the arguments of kubectl after "--".
func TestUpgradeHookFakeKubectl(t *testing.T) {
	dir := os.Getenv(fakeKubectlDir)
	if dir == "" {
		t.Skip("the kubectl of TestUpgradeHookScript")
	}
	os.Exit(fakeKubectl(dir, flag.Args(), os.Stdout, os.Stderr))
}

// fakeKubectl answers the hook's kubectl commands from the objects in dir,
// <kind>/<name>.json, as kubectl does: it evaluates a jsonpath template with
// client-go's jsonpath, which kubectl uses, with a missing key as empty, and a
// read of a missing object fails unless --ignore-not-found. A read fails with
// the message of the file fail/<kind>.<name>.<format>, when it exists, for the
// format name or jsonpath. It accepts every delete of a StatefulSet, which the
// test then finds in the calls; any other command fails.
func fakeKubectl(dir string, args []string, stdout, stderr io.Writer) int {
	unexpected := func() int {
		fmt.Fprintf(stderr, "fake kubectl: unexpected command %q\n", args)
		return 3
	}
	if len(args) > 1 && args[0] == "delete" && args[1] == "statefulset" {
		return 0
	}
	if len(args) < 3 || args[0] != "get" {
		return unexpected()
	}
	kind, name, output, ignoreNotFound := args[1], args[2], "", false
	for i := 3; i < len(args); i++ {
		switch {
		case args[i] == "--ignore-not-found":
			ignoreNotFound = true
		case args[i] == "-n" && i+1 < len(args) && args[i+1] == "cetirun-example":
			i++
		case args[i] == "-o" && i+1 < len(args):
			output = args[i+1]
			i++
		default:
			return unexpected()
		}
	}
	format := "jsonpath"
	if output == "name" {
		format = "name"
	} else if !strings.HasPrefix(output, "jsonpath=") {
		return unexpected()
	}
	if message, err := os.ReadFile(filepath.Join(dir, "fail", kind+"."+name+"."+format)); err == nil {
		fmt.Fprintln(stderr, string(message))
		return 1
	}
	raw, err := os.ReadFile(filepath.Join(dir, kind, name+".json"))
	if errors.Is(err, fs.ErrNotExist) {
		if ignoreNotFound {
			return 0
		}
		fmt.Fprintf(stderr, "Error from server (NotFound): %s %q not found\n", kind, name)
		return 1
	}
	var obj any
	if err == nil {
		err = json.Unmarshal(raw, &obj)
	}
	if err != nil {
		fmt.Fprintln(stderr, "fake kubectl:", err)
		return 3
	}
	if format == "name" {
		resources := map[string]string{"statefulset": "statefulset.apps", "pod": "pod", "pvc": "persistentvolumeclaim"}
		fmt.Fprintf(stdout, "%s/%s\n", resources[kind], name)
		return 0
	}
	path := jsonpath.New("fake")
	path.AllowMissingKeys(true)
	if err := path.Parse(strings.TrimPrefix(output, "jsonpath=")); err != nil {
		fmt.Fprintln(stderr, "error: error parsing jsonpath:", err)
		return 1
	}
	if err := path.Execute(stdout, obj); err != nil {
		fmt.Fprintln(stderr, "error: error executing jsonpath:", err)
		return 1
	}
	return 0
}

// writeFakeKubectl writes into dir the objects, by "<kind>/<name>", and the
// reads that fail, by "<kind>/<name>" for a jsonpath read and
// "<kind>/<name> name" for -o name, and a kubectl that logs its arguments in
// dir/calls and runs fakeKubectl.
func writeFakeKubectl(t *testing.T, dir string, objects map[string]map[string]any, fail map[string]string) {
	t.Helper()
	write := func(path string, data []byte, mode os.FileMode) {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, data, mode); err != nil {
			t.Fatal(err)
		}
	}
	for key, obj := range objects {
		kind, name, _ := strings.Cut(key, "/")
		raw, err := json.Marshal(obj)
		if err != nil {
			t.Fatal(err)
		}
		write(filepath.Join(dir, kind, name+".json"), raw, 0o644)
	}
	for key, message := range fail {
		read, format, _ := strings.Cut(key, " ")
		if format == "" {
			format = "jsonpath"
		}
		kind, name, _ := strings.Cut(read, "/")
		write(filepath.Join(dir, "fail", kind+"."+name+"."+format), []byte(message), 0o644)
	}
	binary, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	stub := "#!/bin/sh\n" + `printf '%s\n' "$*" >> "$STUB_DIR/calls"` + "\n" +
		"exec " + shellQuote(binary) + ` -test.run='^TestUpgradeHookFakeKubectl$' -- "$@"` + "\n"
	write(filepath.Join(dir, "kubectl"), []byte(stub), 0o755)
}

func TestUpgradeHookScript(t *testing.T) {
	shell, err := exec.LookPath("sh")
	if runtime.GOOS == "windows" || err != nil {
		t.Skip("requires a POSIX sh")
	}
	for _, tc := range []struct {
		// persistence is the rendered persistence values, with the size 120Gi
		// unless it says otherwise. The live StatefulSet is the one that the same
		// values render, as Kubernetes keeps it, with its Pod; live sets their
		// fields (liveObjects). missing removes the StatefulSet.
		name, getError, missing string
		// failRead names an object, "<kind>/<name>", whose jsonpath reads fail.
		failRead    string
		persistence map[string]any
		live        map[string]string
		// claims are the claims that exist; nil means only the one that the Pod
		// mounts (mountedClaims).
		claims map[string]hookClaim
		// deletes is the orphan delete of the StatefulSet, the hook's only call
		// but reads; without it, the hook only reads.
		succeeds, deletes bool
		// output is in the hook's output, and absent is not.
		output, absent string
	}{
		// The image user's HOME made every kubectl call fail like this; the hook
		// must not treat it as a missing StatefulSet.
		{name: "kubectl error", getError: "error: stat /dev/null/.kube/config: not a directory", output: "not a directory"},
		{name: "missing StatefulSet", missing: "yes", succeeds: true, output: "not found, nothing to do"},
		{name: "unchanged", succeeds: true, output: "No immutable field changes detected"},
		{name: "unchanged with a storage class and another access mode",
			persistence: map[string]any{"storageClass": "managed-csi-premium", "accessMode": "ReadWriteOncePod"},
			succeeds:    true, output: "No immutable field changes detected"},
		{name: "unchanged with the cluster's default storage class", persistence: map[string]any{"storageClass": ""},
			succeeds: true, output: "No immutable field changes detected"},
		// Kubernetes keeps 1024Gi as 1Ti.
		{name: "same size in canonical form", persistence: map[string]any{"size": "1024Gi"}, succeeds: true,
			output: "No immutable field changes detected"},
		{name: "grown volume", live: map[string]string{liveSize: "100Gi"}, succeeds: true, deletes: true,
			output: "volumeClaimTemplate size: '100Gi' -> '120Gi'"},
		{name: "grown volume to a size in another form", persistence: map[string]any{"size": "1024Gi"},
			live: map[string]string{liveSize: "1000Gi"}, succeeds: true, deletes: true,
			output: "volumeClaimTemplate size: '1000Gi' -> '1024Gi'"},
		{name: "changed storage class", live: map[string]string{liveClass: "other"}, succeeds: true,
			deletes: true, output: "volumeClaimTemplate storageClassName: 'other' -> 'default'"},
		{name: "changed access mode", live: map[string]string{liveAccessMode: "ReadWriteOncePod"},
			succeeds: true, deletes: true, output: "volumeClaimTemplate accessMode: 'ReadWriteOncePod' -> 'ReadWriteOnce'"},
		// A StatefulSet with another selector could take over no orphaned Pod.
		{name: "changed selector", live: map[string]string{liveSelectorName: "other"},
			output: "selector app.kubernetes.io/name: 'other' -> 'cetirun'"},
		// Its recovery deletes only the StatefulSet object: a normal deletion would take the HOME claim with it
		// when persistence.retainPolicy is Delete. The whole command is on one line, so that it is copied whole.
		{name: "changed selector, recovery", live: map[string]string{liveSelectorName: "other"},
			output: "Or keep the new selector: before the upgrade, delete only the StatefulSet object, so that its HOME " +
				"claim\nstays also with persistence.retainPolicy Delete:\n" +
				"kubectl delete statefulset cetirun-example -n cetirun-example --cascade=orphan\n" +
				"When it is gone, delete its Pod cetirun-example-0.\n",
			absent: "helm.sh/resource-policy"},
		{name: "changed selector, recovery keeps the claim of the StatefulSet",
			live:   map[string]string{liveSelectorName: "other"},
			output: "then mounts the same HOME claim, data-cetirun-example-0."},
		{name: "changed selector, recovery keeps an existing claim",
			persistence: map[string]any{"existingClaim": "home-example"},
			live:        map[string]string{liveSelectorName: "other"},
			output:      "then mounts the same HOME claim, home-example."},
		{name: "changed selector, recovery keeps the claim of the chart",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false},
			live:        map[string]string{liveSelectorName: "other"},
			output:      "then mounts the same HOME claim, cetirun-example-data."},
		// An emptyDir HOME does not outlive the running Pod: only reverting the selector keeps it.
		{name: "changed selector, HOME in an emptyDir", persistence: map[string]any{"enabled": false},
			live: map[string]string{liveSelectorName: "other"},
			output: "Set nameOverride back.\nHOME of the running Pod is in an emptyDir.\n" +
				"HOME of a new Pod would be in an emptyDir, without the files of the running one.",
			absent: "--cascade=orphan"},
		// The Pod tells where it keeps HOME: a rollout to a claim may not have replaced it yet.
		{name: "changed selector, the running Pod still has an emptyDir HOME",
			live: map[string]string{liveSelectorName: "other", livePodHome: "cetirun-example-0/"},
			output: "HOME of the running Pod is in an emptyDir.\n" +
				"HOME of a new Pod would be in the claim data-cetirun-example-0, without the files of the running one.",
			absent: "--cascade=orphan"},
		{name: "changed selector, no running Pod",
			live:   map[string]string{liveSelectorName: "other", livePodHome: ""},
			output: "Set nameOverride back.\nNo Pod cetirun-example-0 runs, so the hook cannot tell where it kept HOME.",
			absent: "--cascade=orphan"},
		{name: "changed selector, HOME in another claim than the new one",
			persistence: map[string]any{"existingClaim": "home-example"},
			live: map[string]string{liveSelectorName: "other", liveClaimNames: "data",
				livePodHome: "cetirun-example-0/data-cetirun-example-0"},
			output: "HOME of the running Pod is in the claim data-cetirun-example-0.\n" +
				"HOME of a new Pod would be in the claim home-example, without the files of the running one.",
			absent: "--cascade=orphan"},
		{name: "changed selector, HOME from a claim to an emptyDir", persistence: map[string]any{"enabled": false},
			live: map[string]string{liveSelectorName: "other",
				livePodHome: "cetirun-example-0/home-example"},
			output: "HOME of the running Pod is in the claim home-example.\n" +
				"HOME of a new Pod would be in an emptyDir, without the files of the running one.",
			absent: "--cascade=orphan"},
		{name: "changed selector, HOME from an emptyDir to the claim of the chart",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false},
			live:        map[string]string{liveSelectorName: "other", livePodHome: "cetirun-example-0/"},
			output: "HOME of the running Pod is in an emptyDir.\n" +
				"HOME of a new Pod would be in the claim cetirun-example-data, without the files of the running one.",
			absent: "--cascade=orphan"},
		// Helm deletes a claim that this release created and the new values no longer create, also when they name it
		// as an existing claim. Reverting only the selector would not keep it: the values that create it go back too,
		// or the claim is kept out of the deletions of Helm first.
		{name: "changed selector, the claim of the chart named as an existing claim",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			output:      "Set nameOverride back.\n" + upgradeHookDroppedMessage + "HOME of the running Pod is in that claim.\n",
			absent:      "--cascade=orphan"},
		// So also at zero replicas: no Pod mounts the claim, and the upgrade still deletes it.
		{name: "changed selector, no Pod, the claim of the chart named as an existing claim",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other", livePodHome: ""},
			claims:      map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"}},
			output:      upgradeHookDroppedMessage + "No Pod cetirun-example-0 runs, so the hook cannot tell where it kept HOME.",
			absent:      "--cascade=orphan"},
		// A claim that Helm keeps out of its deletions stays: the new StatefulSet can mount it.
		{name: "changed selector, the kept claim of the chart named as an existing claim",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			claims:      map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"}},
			output: "kubectl delete statefulset cetirun-example -n cetirun-example --cascade=orphan\n" +
				"When it is gone, delete its Pod cetirun-example-0.\n" +
				"The new StatefulSet of the same name then mounts the same HOME claim, cetirun-example-data.",
			absent: "helm.sh/resource-policy"},
		{name: "changed selector, the claim of the chart with another resource policy",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			claims:      map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "delete"}},
			output:      upgradeHookDroppedMessage + "HOME of the running Pod is in that claim.\n",
			absent:      "--cascade=orphan"},
		// Helm deletes what the release's last revision has, which the hook does not read, also when the claim
		// lost the annotations that name the release, for example in a restore. So a claim of that name whose
		// annotations do not name the release stops the upgrade too, unless it is kept.
		{name: "changed selector, a claim of the name of the chart's claim without the release",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			claims:      map[string]hookClaim{"cetirun-example-data": {}},
			output:      "Set nameOverride back.\n" + upgradeHookDroppedMessage + "HOME of the running Pod is in that claim.\n",
			absent:      "--cascade=orphan"},
		{name: "changed selector, a kept claim of the name of the chart's claim without the release",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			claims:      map[string]hookClaim{"cetirun-example-data": {policy: "keep"}},
			output:      "The new StatefulSet of the same name then mounts the same HOME claim, cetirun-example-data.",
			absent:      "Helm deletes it"},
		// Keeping a claim does not stop a deletion already asked for: the claim goes once no Pod mounts it.
		{name: "changed selector, the kept claim of the chart is being deleted",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep",
				deleting: upgradeHookDeleting}},
			output: "Set nameOverride back.\nThe claim cetirun-example-data, which the chart creates, is being deleted: " +
				"it goes, with its files, once no Pod\nmounts it. Copy its files out of the Pod that mounts it before that " +
				"Pod stops.\nHOME of the running Pod is in that claim.\n",
			absent: "--cascade=orphan"},
		{name: "changed selector, HOME from the claim of the chart to the claim template",
			live: map[string]string{liveSelectorName: "other", liveClaimNames: "",
				livePodHome: "cetirun-example-0/cetirun-example-data"},
			output: "Set nameOverride back.\n" + upgradeHookDroppedMessage + "HOME of the running Pod is in that claim.\n",
			absent: "--cascade=orphan"},
		// A claim of the chart that does not hold HOME: the upgrade deletes it, and it also stops the upgrade that
		// would create the Pod again. So the recovery, which removes the Pod, waits until that claim no longer stops it.
		{name: "changed selector, recovery withheld while a claim of the chart beside HOME stops the upgrade",
			live: map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"},
				"data-cetirun-example-0": {}},
			output: "Set nameOverride back.\n" + upgradeHookDroppedMessage + upgradeHookHeldBackMessage,
			absent: "--cascade=orphan"},
		// A HOME claim that is being deleted goes once no Pod mounts it: copying its files out comes first.
		{name: "changed selector, a claim of the chart beside HOME that is being deleted",
			live: map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"},
				"data-cetirun-example-0": {deleting: upgradeHookDeleting}},
			output: upgradeHookDroppedMessage + "HOME of the running Pod is in the claim data-cetirun-example-0, which is " +
				"being deleted: it goes, with its\nfiles, once no Pod mounts it. Copy the files of HOME out of the running " +
				"Pod before it stops.",
			absent: "do not delete the Pod"},
		{name: "changed selector, recovery beside a kept claim of the chart",
			live: map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"},
				"data-cetirun-example-0": {}},
			output: "kubectl delete statefulset cetirun-example -n cetirun-example --cascade=orphan\n" +
				"When it is gone, delete its Pod cetirun-example-0.\n" +
				"The new StatefulSet of the same name then mounts the same HOME claim, data-cetirun-example-0.",
			absent: "helm.sh/resource-policy"},
		// Removing the Pod lets a claim that is being deleted go, whatever its resource policy: the recovery, which
		// removes the Pod, is only for a claim that stays.
		{name: "changed selector, recovery withheld while the claim of the StatefulSet is being deleted",
			live:   map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"data-cetirun-example-0": {deleting: upgradeHookDeleting}},
			output: "HOME of the running Pod is in the claim data-cetirun-example-0, which is being deleted: it goes, " +
				"with its\nfiles, once no Pod mounts it. Copy the files of HOME out of the running Pod before it stops.",
			absent: "--cascade=orphan"},
		{name: "changed selector, recovery withheld while the kept claim of the chart is being deleted",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false},
			live:        map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep",
				deleting: upgradeHookDeleting}},
			output: "HOME of the running Pod is in the claim cetirun-example-data, which is being deleted",
			absent: "--cascade=orphan"},
		{name: "changed selector, recovery withheld without the claim",
			live:   map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{},
			output: "HOME of the running Pod is in the claim data-cetirun-example-0, which the hook does not find.",
			absent: "--cascade=orphan"},
		{name: "changed selector and grown volume",
			live:   map[string]string{liveInstance: "other", liveSize: "100Gi"},
			output: "selector app.kubernetes.io/instance: 'other' -> 'cetirun-example'; volumeClaimTemplate size"},
		// Without a change of the selector, the hook replaces the StatefulSet, and Helm deletes the claim of the
		// chart when the new values do not create it. So the hook replaces nothing then.
		{name: "claim template instead of the claim of the chart",
			live: map[string]string{liveClaimNames: "",
				livePodHome: "cetirun-example-0/cetirun-example-data"},
			output: "Immutable StatefulSet fields changed: volumeClaimTemplate names: '' -> 'data'; \n" +
				upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		// Also for a suspended Agent: no Pod mounts the claim, and Helm deletes it.
		{name: "claim template instead of the claim of the chart, no Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"}},
			output: "Immutable StatefulSet fields changed: volumeClaimTemplate names: '' -> 'data'; \n" +
				upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		{name: "claim template instead of the kept claim of the chart",
			live:     map[string]string{liveClaimNames: "", livePodHome: ""},
			claims:   map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"}},
			succeeds: true, deletes: true,
			output: "volumeClaimTemplate names: '' -> 'data'; \nOrphan-deleting StatefulSet cetirun-example"},
		// The new StatefulSet takes the running Pod over only when the Pod already mounts the claim of its claim
		// template: Kubernetes does not change the volumes of a Pod, so the controller would fail to bring the Pod in
		// line, and its rollout would not replace the Pod. Without a Pod, or with the Pod on that claim, it goes on.
		{name: "claim template instead of the kept claim of the chart, with its Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: "cetirun-example-0/cetirun-example-data"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"}},
			output: "Immutable StatefulSet fields changed: volumeClaimTemplate names: '' -> 'data'; \n" +
				upgradeHookTakeoverMessage("cetirun-example-data", true),
			absent: "Orphan-deleting"},
		{name: "claim template instead of an existing claim, with its Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: "cetirun-example-0/home-example"},
			output: upgradeHookTakeoverMessage("home-example", true), absent: "Orphan-deleting"},
		{name: "claim template instead of an emptyDir, with its Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: "cetirun-example-0/"},
			output: upgradeHookTakeoverMessage("", true), absent: "Orphan-deleting"},
		{name: "failed read of the Pod before the replacement", live: map[string]string{liveSize: "100Gi"},
			failRead: "pod/cetirun-example-0", output: "unable to return a response", absent: "Orphan-deleting"},
		// kubectl replaces an annotation that has another value only with --overwrite.
		{name: "claim template instead of the claim of the chart with another resource policy, no Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "delete"}},
			output: "kubectl annotate pvc cetirun-example-data -n cetirun-example helm.sh/resource-policy=keep --overwrite\n" +
				"So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		{name: "claim template instead of the claim of the chart that is being deleted",
			live: map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep",
				deleting: upgradeHookDeleting}},
			output: "The claim cetirun-example-data, which the chart creates, is being deleted",
			absent: "Orphan-deleting"},
		// An existing claim or an emptyDir instead of the claim of the chart changes no field of the StatefulSet, and
		// Helm still deletes the claim.
		{name: "existing claim instead of the claim of the chart", persistence: map[string]any{"existingClaim": "home-example"},
			live:   map[string]string{livePodHome: "cetirun-example-0/cetirun-example-data"},
			output: upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Immutable StatefulSet fields changed"},
		{name: "an emptyDir instead of the claim of the chart", persistence: map[string]any{"enabled": false},
			live:   map[string]string{livePodHome: "cetirun-example-0/cetirun-example-data"},
			output: upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n"},
		// So also without a StatefulSet.
		{name: "missing StatefulSet, the claim of the chart", missing: "yes",
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"}},
			output: "StatefulSet cetirun-example not found.\n" + upgradeHookDroppedMessage +
				"So the upgrade stops before Helm changes anything.\n"},
		{name: "missing StatefulSet, the kept claim of the chart", missing: "yes",
			claims:   map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"}},
			succeeds: true, output: "not found, nothing to do"},
		// Helm keeps a claim only when its annotation is exactly "keep": a YAML block scalar can end it with a
		// newline, which command substitution would drop from the last field that the hook reads.
		{name: "claim template instead of the claim of the chart kept with a newline",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep\n"}},
			output: upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		// The hook reads the resource policy after the name and the deletionTimestamp only: a slash in another
		// annotation, such as a release name that a restore changed, does not shift it.
		{name: "claim template instead of the kept claim of the chart, with a slash in its release annotation",
			live:     map[string]string{liveClaimNames: "", livePodHome: ""},
			claims:   map[string]hookClaim{"cetirun-example-data": {release: "restored/cetirun-example", policy: "keep"}},
			succeeds: true, deletes: true,
			output: "volumeClaimTemplate names: '' -> 'data'; \nOrphan-deleting StatefulSet cetirun-example"},
		{name: "claim template instead of the claim of the chart, with a slash in its release annotation",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "restored/cetirun-example"}},
			output: upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		{name: "claim template instead of the claim of the chart kept with a space",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep "}},
			output: upgradeHookDroppedMessage, absent: "Orphan-deleting"},
		// An upgrade that did not finish can leave the Pod of ordinal zero without its StatefulSet. A StatefulSet of
		// the same name takes it over only when its selector matches the Pod's labels, as in "missing StatefulSet".
		{name: "missing StatefulSet, no Pod", missing: "yes", live: map[string]string{livePodHome: ""}, succeeds: true,
			output: "not found, nothing to do", absent: "runs with other labels"},
		{name: "missing StatefulSet, its Pod with another selector", missing: "yes",
			live: map[string]string{liveSelectorName: "other"},
			output: "StatefulSet cetirun-example not found, but its Pod cetirun-example-0 runs with other labels than the " +
				"new selector:\napp.kubernetes.io/name 'other' -> 'cetirun', app.kubernetes.io/instance 'cetirun-example' -> " +
				"'cetirun-example'.\nA StatefulSet of this name with the new selector could not take over that Pod, nor " +
				"create its Pod while\nthat one keeps the name. Set nameOverride back.\n" +
				"Or keep the new selector: before the upgrade, delete the Pod cetirun-example-0.\n" +
				"The new StatefulSet of the same name then mounts the same HOME claim, data-cetirun-example-0.\n",
			absent: "--cascade=orphan"},
		{name: "missing StatefulSet, its Pod of another instance", missing: "yes",
			live:   map[string]string{liveInstance: "other"},
			output: "app.kubernetes.io/name 'cetirun' -> 'cetirun', app.kubernetes.io/instance 'other' -> 'cetirun-example'."},
		{name: "missing StatefulSet, its Pod with another selector and a claim that is being deleted", missing: "yes",
			live:   map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"data-cetirun-example-0": {deleting: upgradeHookDeleting}},
			output: "HOME of the running Pod is in the claim data-cetirun-example-0, which is being deleted",
			absent: "delete the Pod"},
		{name: "missing StatefulSet, its Pod with another selector and the claim of the chart", missing: "yes",
			persistence: map[string]any{"useStatefulSetVolumeClaim": false, "existingClaim": "cetirun-example-data"},
			live:        map[string]string{liveSelectorName: "other"},
			output:      "Set nameOverride back.\n" + upgradeHookDroppedMessage + "HOME of the running Pod is in that claim.\n",
			absent:      "delete the Pod"},
		{name: "missing StatefulSet, its Pod with another selector beside a claim of the chart", missing: "yes",
			live: map[string]string{liveSelectorName: "other"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"},
				"data-cetirun-example-0": {}},
			output: "that one keeps the name. Set nameOverride back.\n" + upgradeHookDroppedMessage + upgradeHookHeldBackMessage,
			absent: "Or keep the new selector"},
		{name: "missing StatefulSet, its Pod with another selector and HOME in an emptyDir", missing: "yes",
			persistence: map[string]any{"enabled": false}, live: map[string]string{liveSelectorName: "other"},
			output: "HOME of the running Pod is in an emptyDir.\n", absent: "delete the Pod"},
		// With the new labels, a StatefulSet of that name adopts the Pod, but with a claim template only a Pod that
		// already mounts the claim of the template: the controller cannot change the volumes of the Pod.
		{name: "missing StatefulSet, its Pod with the new labels and HOME in the kept claim of the chart", missing: "yes",
			live:   map[string]string{livePodHome: "cetirun-example-0/cetirun-example-data"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example", policy: "keep"}},
			output: "StatefulSet cetirun-example not found, but its Pod cetirun-example-0 runs.\n" +
				upgradeHookTakeoverMessage("cetirun-example-data", false),
			absent: "nothing to do"},
		{name: "missing StatefulSet, its Pod with the new labels and HOME in an existing claim", missing: "yes",
			live: map[string]string{livePodHome: "cetirun-example-0/home-example"},
			output: "StatefulSet cetirun-example not found, but its Pod cetirun-example-0 runs.\n" +
				upgradeHookTakeoverMessage("home-example", false),
			absent: "nothing to do"},
		{name: "missing StatefulSet, its Pod with the new labels and HOME in an emptyDir", missing: "yes",
			live: map[string]string{livePodHome: "cetirun-example-0/"},
			output: "StatefulSet cetirun-example not found, but its Pod cetirun-example-0 runs.\n" +
				upgradeHookTakeoverMessage("", false),
			absent: "nothing to do"},
		// The decisions come in the same order with and without the StatefulSet: the claim of the chart stops the
		// upgrade before the HOME of the Pod is examined.
		{name: "missing StatefulSet, its Pod with the new labels and HOME in an existing claim beside a claim of the chart",
			missing: "yes", live: map[string]string{livePodHome: "cetirun-example-0/home-example"},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "cetirun-example"}, "home-example": {}},
			output: "StatefulSet cetirun-example not found.\n" + upgradeHookDroppedMessage +
				"So the upgrade stops before Helm changes anything.\n",
			absent: "The running Pod"},
		// Without a claim template, the new StatefulSet adopts the Pod, and its rollout replaces it.
		{name: "missing StatefulSet, its Pod with HOME elsewhere, without a claim template", missing: "yes",
			persistence: map[string]any{"existingClaim": "home-example"},
			live:        map[string]string{livePodHome: "cetirun-example-0/data-cetirun-example-0"},
			succeeds:    true, output: "not found, nothing to do", absent: "The running Pod"},
		{name: "failed read of the Pod without its StatefulSet", missing: "yes", failRead: "pod/cetirun-example-0",
			output: "unable to return a response", absent: "not found, nothing to do"},
		// A size of the claim template changes only the StatefulSet, but Helm can still delete a claim of the
		// chart's name that the new values do not create: unless it is kept, the hook replaces nothing.
		{name: "grown volume beside a claim of the name of the chart's claim without the release",
			live:   map[string]string{liveSize: "100Gi"},
			claims: map[string]hookClaim{"cetirun-example-data": {}, "data-cetirun-example-0": {}},
			output: "Immutable StatefulSet fields changed: volumeClaimTemplate size: '100Gi' -> '120Gi'; \n" +
				upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		{name: "grown volume beside a kept claim of the name of the chart's claim without the release",
			live:     map[string]string{liveSize: "100Gi"},
			claims:   map[string]hookClaim{"cetirun-example-data": {policy: "keep"}, "data-cetirun-example-0": {}},
			succeeds: true, deletes: true, output: "volumeClaimTemplate size: '100Gi' -> '120Gi'"},
		// A suspended Agent, with no Pod, whose HOME claim a restore created again without the annotations of Helm.
		{name: "claim template instead of a restored claim of the chart, no Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {}},
			output: "Immutable StatefulSet fields changed: volumeClaimTemplate names: '' -> 'data'; \n" +
				upgradeHookDroppedMessage + "So the upgrade stops before the hook or Helm changes anything.\n",
			absent: "Orphan-deleting"},
		{name: "claim template instead of a claim of the chart's name from another release, no Pod",
			live:   map[string]string{liveClaimNames: "", livePodHome: ""},
			claims: map[string]hookClaim{"cetirun-example-data": {release: "other"}},
			output: upgradeHookDroppedMessage, absent: "Orphan-deleting"},
		{name: "missing StatefulSet, a restored claim of the chart", missing: "yes",
			claims: map[string]hookClaim{"cetirun-example-data": {}},
			output: "StatefulSet cetirun-example not found.\n" + upgradeHookDroppedMessage +
				"So the upgrade stops before Helm changes anything.\n"},
		{name: "failed read", live: map[string]string{liveSize: "100Gi"}, failRead: "statefulset/cetirun-example",
			output: "unable to return a response"},
		{name: "failed read of the HOME of the Pod", persistence: map[string]any{"existingClaim": "home-example"},
			live: map[string]string{liveSelectorName: "other"}, failRead: "pod/cetirun-example-0",
			output: "unable to return a response", absent: "--cascade=orphan"},
		{name: "failed read of the claim of the chart", live: map[string]string{liveSize: "100Gi"},
			failRead: "pvc/cetirun-example-data", output: "unable to return a response"},
		{name: "failed read of the claim that holds HOME", live: map[string]string{liveSelectorName: "other"},
			failRead: "pvc/data-cetirun-example-0", output: "unable to return a response", absent: "--cascade=orphan"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := upgradeHookInput("hermes")
			persistence := object(input["persistence"])
			for key, value := range tc.persistence {
				persistence[key] = value
			}
			script := upgradeHookScript(t, upgradeHookJob(t, input))
			sts, pod := liveObjects(t, upgradeStatefulSet(t, input), tc.live)
			claims := tc.claims
			if claims == nil {
				claims = mountedClaims(pod)
			}
			name := text(object(sts["metadata"])["name"])
			objects := map[string]map[string]any{}
			if tc.missing == "" {
				objects["statefulset/"+name] = sts
			}
			if pod != nil {
				objects["pod/"+text(object(pod["metadata"])["name"])] = pod
			}
			for claim, fields := range claims {
				objects["pvc/"+claim] = claimObject(claim, fields)
			}
			fail := map[string]string{}
			if tc.getError != "" {
				fail["statefulset/"+name+" name"] = tc.getError
			}
			if tc.failRead != "" {
				fail[tc.failRead] = "error: the server was unable to return a response"
			}
			dir := t.TempDir()
			writeFakeKubectl(t, dir, objects, fail)
			cmd := exec.Command(shell, "-c", script)
			cmd.Env = append(os.Environ(), "PATH="+dir+string(os.PathListSeparator)+os.Getenv("PATH"), "STUB_DIR="+dir,
				fakeKubectlDir+"="+dir)
			out, err := cmd.CombinedOutput()
			if (err == nil) != tc.succeeds {
				t.Fatalf("exit error %v, want success %v; output:\n%s", err, tc.succeeds, out)
			}
			if !strings.Contains(string(out), tc.output) {
				t.Fatalf("output lacks %q:\n%s", tc.output, out)
			}
			if tc.absent != "" && strings.Contains(string(out), tc.absent) {
				t.Fatalf("output has %q:\n%s", tc.absent, out)
			}
			calls, err := os.ReadFile(filepath.Join(dir, "calls"))
			if err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(script, `STS_NAME="`+name+`"`) {
				t.Fatalf("the hook script does not name the StatefulSet %s", name)
			}
			// The fake accepts every delete of a StatefulSet, so the calls tell what the hook changed: a case that
			// stops, or that replaces nothing, makes no call but reads; a case that replaces the StatefulSet makes
			// exactly its orphan delete.
			var changes []string
			for _, call := range strings.Split(strings.TrimRight(string(calls), "\n"), "\n") {
				if !strings.HasPrefix(call, "get ") {
					changes = append(changes, call)
				}
			}
			var want []string
			if tc.deletes {
				want = []string{"delete statefulset " + name + " -n cetirun-example --cascade=orphan --timeout=90s"}
			}
			if !slices.Equal(changes, want) {
				t.Fatalf("kubectl calls other than reads %q, want %q; calls:\n%s", changes, want, calls)
			}
		})
	}
}

// The hook compares sizes in the canonical form in which Kubernetes keeps the
// StatefulSet. Otherwise a size such as 1024Gi, which Kubernetes keeps as 1Ti,
// would replace the StatefulSet object at each upgrade.
func TestUpgradeHookWritesSizesInCanonicalForm(t *testing.T) {
	shell, err := exec.LookPath("sh")
	if runtime.GOOS == "windows" || err != nil {
		t.Skip("requires a POSIX sh")
	}
	script := upgradeHookScript(t, upgradeHookJob(t, upgradeHookInput("hermes")))
	function := regexp.MustCompile(`(?ms)^canonical\(\) \{$.*?^\}$`).FindString(script)
	if function == "" {
		t.Fatal("the hook script defines no canonical function")
	}
	canonical := func(size string) string {
		out, err := exec.Command(shell, "-c", "set -e\n"+function+"\ncanonical \"$1\"", "sh", size).CombinedOutput()
		if err != nil {
			t.Fatalf("canonical %s: %v\n%s", size, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	// Whole numbers with or without a suffix: the form of Kubernetes.
	for _, size := range []string{
		"120Gi", "1024Gi", "2048Mi", "1536Mi", "1048576Ki", "1Ti", "1024Pi",
		"1000M", "1500M", "1000000k", "100", "1000", "128974848000",
	} {
		quantity := resource.MustParse(size)
		if got, want := canonical(size), quantity.String(); got != want {
			t.Errorf("canonical %s = %s, Kubernetes keeps %s", size, got, want)
		}
	}
	// Other forms stay as they are.
	for _, size := range []string{"1.5Gi", "0.5Ti", "1e3", "100m", "1Ei", "010Gi", "0", "1234567890123456789Ki"} {
		if got := canonical(size); got != size {
			t.Errorf("canonical %s = %s, want it unchanged", size, got)
		}
	}
}
