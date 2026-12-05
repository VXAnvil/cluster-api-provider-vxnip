// Package v1alpha1 contains the VXNIP inventory and allocation API.
// +groupName=vxnip.infrastructure.cluster.x-k8s.io
// +kubebuilder:object:generate=true
package v1alpha1

import (
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/scheme"
)

var GroupVersion = schema.GroupVersion{
	Group: "vxnip.infrastructure.cluster.x-k8s.io", Version: "v1alpha1",
}

var SchemeBuilder = &scheme.Builder{GroupVersion: GroupVersion}

var InfrastructureGroupVersion = schema.GroupVersion{
	Group: "infrastructure.cluster.x-k8s.io", Version: "v1alpha1",
}

// AddInfrastructureToScheme registers NVKE-facing aliases for the three CAPI
// kinds. Hosts remain in one inventory across both API groups.
func AddInfrastructureToScheme(scheme *runtime.Scheme) {
	scheme.AddKnownTypes(InfrastructureGroupVersion,
		&VXNIPMachine{}, &VXNIPMachineList{},
		&VXNIPCluster{}, &VXNIPClusterList{},
		&VXNIPMachineTemplate{}, &VXNIPMachineTemplateList{},
	)
	metav1.AddToGroupVersion(scheme, InfrastructureGroupVersion)
}

func init() {
	SchemeBuilder.Register(
		&VXNIPHost{}, &VXNIPHostList{},
		&VXNIPMachine{}, &VXNIPMachineList{},
		&VXNIPCluster{}, &VXNIPClusterList{},
		&VXNIPMachineTemplate{}, &VXNIPMachineTemplateList{},
	)
}

type VXNIPHostSpec struct {
	// MachineID is the full machine ID hash reported by the node.
	// +kubebuilder:validation:Pattern=`^[a-f0-9]{64}$`
	MachineID string `json:"machineID"`

	// SSHTarget is a trusted OpenSSH destination.
	// +kubebuilder:validation:Pattern=`^([a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.:-]*$`
	// +kubebuilder:validation:MaxLength=255
	SSHTarget string `json:"sshTarget,omitempty"`

	// ConnectionMode selects outbound Agent control. Empty preserves legacy SSH hosts.
	// +kubebuilder:validation:Enum=Agent;SSH
	ConnectionMode string `json:"connectionMode,omitempty"`

	// AllowBootstrap opts a dedicated lab machine into kubeadm bootstrap and reset.
	AllowBootstrap bool `json:"allowBootstrap,omitempty"`

	// NodeIP is the verified, routable IPv4 address used by NVKE.
	// +kubebuilder:validation:Format=ipv4
	NodeIP string `json:"nodeIP,omitempty"`

	// ManagedAddress allows enrollment to refresh the address of an idle host.
	ManagedAddress bool `json:"managedAddress,omitempty"`
}

type HostClaim struct {
	Namespace string    `json:"namespace"`
	Name      string    `json:"name"`
	UID       types.UID `json:"uid"`
}

type VXNIPHostStatus struct {
	Hardware           *apiextensionsv1.JSON `json:"hardware,omitempty"`
	ObservedAt         *metav1.Time          `json:"observedAt,omitempty"`
	ObservedGeneration int64                 `json:"observedGeneration,omitempty"`
	DiscoveryReady     bool                  `json:"discoveryReady,omitempty"`
	// +kubebuilder:validation:Enum=ProbeFailed;IdentityMismatch;Verified;AgentOffline;AddressChanged;SSHAuthenticationFailed;SSHHostKeyMismatch;SSHTimeout;SSHUnreachable;RemotePrerequisiteFailed;InventoryInvalid
	DiscoveryReason string `json:"discoveryReason,omitempty"`
	// DiscoveryMessage is a credential-free explanation of the latest probe.
	// +kubebuilder:validation:MaxLength=512
	DiscoveryMessage string `json:"discoveryMessage,omitempty"`
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
	Claim      *HostClaim         `json:"claim,omitempty"`
	// ReportedNodeIP is authenticated inventory, not permission to move an allocation.
	// +kubebuilder:validation:Format=ipv4
	ReportedNodeIP         string               `json:"reportedNodeIP,omitempty"`
	AddressRecovery        *HostAddressRecovery `json:"addressRecovery,omitempty"`
	AddressRecoveryVersion int                  `json:"addressRecoveryVersion,omitempty"`
}

// HostAddressRecovery binds a coordinated worker address move to its original claim.
type HostAddressRecovery struct {
	ID string `json:"id"`
	// +kubebuilder:validation:Format=ipv4
	FromIP string `json:"fromIP"`
	// +kubebuilder:validation:Format=ipv4
	ToIP     string    `json:"toIP"`
	OwnerUID types.UID `json:"ownerUID"`
	// +kubebuilder:validation:Enum=Prepared;Applied;Verified
	Phase string `json:"phase"`
}

// +kubebuilder:object:root=true
// +kubebuilder:resource:scope=Cluster
// +kubebuilder:subresource:status
// +kubebuilder:validation:XValidation:rule="(has(self.spec.connectionMode) && self.spec.connectionMode == 'Agent') || (has(self.spec.sshTarget) && size(self.spec.sshTarget) > 0)",message="SSH hosts require sshTarget"
// +kubebuilder:validation:XValidation:rule="self.metadata.name == 'host-' + self.spec.machineID.substring(0, 32)",message="name must be host- followed by the first 32 characters of spec.machineID"
// +kubebuilder:validation:XValidation:rule="self.spec == oldSelf.spec || (has(self.spec.connectionMode) && self.spec.connectionMode == 'Agent' && (!has(oldSelf.spec.connectionMode) || oldSelf.spec.connectionMode != 'Agent') && self.spec.machineID == oldSelf.spec.machineID && has(self.spec.nodeIP) == has(oldSelf.spec.nodeIP) && (!has(self.spec.nodeIP) || self.spec.nodeIP == oldSelf.spec.nodeIP) && has(self.spec.allowBootstrap) == has(oldSelf.spec.allowBootstrap) && (!has(self.spec.allowBootstrap) || self.spec.allowBootstrap == oldSelf.spec.allowBootstrap) && has(self.spec.managedAddress) == has(oldSelf.spec.managedAddress) && (!has(self.spec.managedAddress) || self.spec.managedAddress == oldSelf.spec.managedAddress)) || (has(oldSelf.spec.managedAddress) && oldSelf.spec.managedAddress && has(self.spec.managedAddress) && self.spec.managedAddress && self.spec.machineID == oldSelf.spec.machineID && has(self.spec.connectionMode) == has(oldSelf.spec.connectionMode) && (!has(self.spec.connectionMode) || self.spec.connectionMode == oldSelf.spec.connectionMode) && has(self.spec.allowBootstrap) == has(oldSelf.spec.allowBootstrap) && (!has(self.spec.allowBootstrap) || self.spec.allowBootstrap == oldSelf.spec.allowBootstrap) && (!has(oldSelf.status) || !has(oldSelf.status.claim))) || (has(oldSelf.status) && has(oldSelf.status.claim) && has(oldSelf.status.addressRecovery) && has(oldSelf.status.reportedNodeIP) && oldSelf.status.addressRecovery.phase == 'Verified' && oldSelf.status.addressRecovery.ownerUID == oldSelf.status.claim.uid && oldSelf.status.addressRecovery.fromIP == oldSelf.spec.nodeIP && oldSelf.status.addressRecovery.toIP == self.spec.nodeIP && oldSelf.status.reportedNodeIP == self.spec.nodeIP && self.spec.machineID == oldSelf.spec.machineID && self.spec.connectionMode == 'Agent' && oldSelf.spec.connectionMode == 'Agent' && self.spec.managedAddress && oldSelf.spec.managedAddress && self.spec.allowBootstrap == oldSelf.spec.allowBootstrap && has(self.spec.sshTarget) == has(oldSelf.spec.sshTarget) && (!has(self.spec.sshTarget) || self.spec.sshTarget == oldSelf.spec.sshTarget))",message="address changes require an idle managed host or verified recovery for the original allocation"
// +kubebuilder:printcolumn:name="Reason",type=string,JSONPath=`.status.discoveryReason`
// +kubebuilder:printcolumn:name="Verified",type=boolean,JSONPath=`.status.discoveryReady`
// +kubebuilder:printcolumn:name="Claim",type=string,JSONPath=`.status.claim.name`
type VXNIPHost struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`
	Spec              VXNIPHostSpec   `json:"spec"`
	Status            VXNIPHostStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true
type VXNIPHostList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []VXNIPHost `json:"items"`
}

type VXNIPMachineSpec struct {
	// BootstrapMode defaults to the existing Cluster API kubeadm path.
	// +kubebuilder:validation:Enum=Kubeadm;NVKE
	BootstrapMode string `json:"bootstrapMode,omitempty"`

	// ProviderID is written by the controller and matches the kubelet provider ID.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=512
	ProviderID string `json:"providerID,omitempty"`

	// HostRef is the name of a cluster-scoped VXNIPHost.
	// +kubebuilder:validation:Pattern=`^host-[a-f0-9]{32}$`
	HostRef string `json:"hostRef"`
}

type VXNIPMachineStatus struct {
	// +kubebuilder:validation:Enum=Pending;Reserved;Provisioned
	Phase string `json:"phase,omitempty"`
	// +kubebuilder:validation:Enum=HostMissing;HostDeleting;HostUnverified;HostClaimed;HostReserved;BootstrapDisabled;WaitingForBootstrap;BootstrapRunning;BootstrapComplete;NodeIPUnverified;BootstrapFailed;ResetFailed
	Reason string `json:"reason,omitempty"`
	// Message reports the operation and a credential-free troubleshooting hint.
	// +kubebuilder:validation:MaxLength=512
	Message string `json:"message,omitempty"`

	// BootstrapStarted records intent before any remote changes.
	BootstrapStarted bool                          `json:"bootstrapStarted,omitempty"`
	Initialization   *InfrastructureInitialization `json:"initialization,omitempty"`
	Addresses        []MachineAddress              `json:"addresses,omitempty"`
}

type MachineAddress struct {
	Type    string `json:"type"`
	Address string `json:"address"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:metadata:labels="cluster.x-k8s.io/v1beta2=v1alpha1"
// +kubebuilder:validation:XValidation:rule="self.spec.hostRef == oldSelf.spec.hostRef",message="hostRef is immutable"
// +kubebuilder:validation:XValidation:rule="has(self.spec.bootstrapMode) == has(oldSelf.spec.bootstrapMode) && (!has(self.spec.bootstrapMode) || self.spec.bootstrapMode == oldSelf.spec.bootstrapMode)",message="bootstrapMode is immutable"
// +kubebuilder:printcolumn:name="Host",type=string,JSONPath=`.spec.hostRef`
// +kubebuilder:printcolumn:name="Phase",type=string,JSONPath=`.status.phase`
// +kubebuilder:printcolumn:name="Reason",type=string,JSONPath=`.status.reason`
type VXNIPMachine struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`
	Spec              VXNIPMachineSpec   `json:"spec"`
	Status            VXNIPMachineStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true
type VXNIPMachineList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []VXNIPMachine `json:"items"`
}
